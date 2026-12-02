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

"""Aggregate builders for finalized stage data files and page metadata.

Maintainer note: workers own staged content and static trees, while this module
owns the coordinator-written aggregate files under `data/`.

- Inputs here must already be trusted coordinator inputs: the effective build
  plan, provider snapshot, worker manifests, and staged page contributions.
- This module summarizes those inputs into emitted contracts; it must not
  rediscover content, invent route ownership, or mutate worker-owned trees
  except for final front matter normalization.
- Renderer-facing files live directly under `data/*.json`. Incremental and
  ownership metadata stays private under `data/_pipeline/*.json`.

If a change needs to answer "who owns this staged path?" or "which unit may
rewrite this aggregate?", keep that answer in the explicit `_pipeline`
metadata instead of burying it in ad hoc coordinator logic.
"""

from __future__ import annotations

import os
import stat
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, cast

from buildish_site_pipeline.build_cache import BuildCache
from buildish_site_pipeline.cli.errors import StageIntegrityError
from buildish_site_pipeline.path_trust import path_resolves_through_symlink
from buildish_site_pipeline.models.emitted.release_designations import ReleaseDesignations
from buildish_site_pipeline.models.emitted.aggregates import (
    ArtifactsDataEntry,
    CandidateAggregateEntry,
    CompatibilityAggregateEntry,
    ComponentsDataEntry,
    ContentIndexEntry,
    LatestCandidateSummary,
    MountAggregateEntry,
    ProvidersDataEntry,
    RedirectAggregateEntry,
    RefAggregateEntry,
    ReleaseAggregateEntry,
    ReleaseNotesAvailability,
    RouteAggregateEntry,
    TranslationSetAggregateEntry,
)
from buildish_site_pipeline.models.authored.site_catalog import (
    CompatibilityAssertionConfig,
    MountConfig,
)
from buildish_site_pipeline.models.authored.artifacts import SupportWindow
from buildish_site_pipeline.models.enums import ContextAction, RecordKind
from buildish_site_pipeline.models.emitted.planning_stage_contract import (
    PipelineDiagnosticEntry,
    StageDataFiles,
    StageManifestV1,
    StageRoots,
)
from buildish_site_pipeline.models.emitted.planning_stage_contract import (
    StageCommand,
)
from buildish_site_pipeline.models.provider.provider_snapshot import (
    ProviderSnapshotDocumentV1,
)
from buildish_site_pipeline.models.emitted.staged_front_matter import (
    PipelineComponentFrontMatter,
    TranslationLinkSummary,
)
from buildish_site_pipeline.planning.types import (
    IndexedProviderRecord,
    ResolvedArtifactConfig,
    ResolvedComponentConfig,
    ResolvedOrigin,
    ResolvedPublicationPolicy,
    SelectedVersionContext,
)
from buildish_site_pipeline.models.validation.paths import validate_stage_relative_path

from .file_writes import write_utf8_text_chunks, write_utf8_text_file
from .front_matter import (
    build_component_front_matter,
    build_page_front_matter,
    build_translation_link,
    finalize_staged_page,
    public_page_path,
    public_page_url,
)
from .incremental_metadata import (
    PersistedUnitContributionsV1,
    RetainedStageIncrementalState,
    build_aggregate_dependency_map,
    build_output_ownership_map,
)
from .destination_claims import DestinationClaim, collect_destination_claims, validate_destination_claims, reconcile_candidate_files
from .ownership import OwnedUnit, build_owned_units
from .release_designations import build_release_designations
from .page_provenance import UnitPageSources, build_page_source_index, page_source_provenance
from .public_safety import public_source_path, sanitize_public_diagnostics
from .publication_paths import public_path_for_context, target_id_for_context, publishes_family_path
from .types import (
    BuildMemo,
    EffectiveBuildPlan,
    NormalizedUnitManifest,
    RememberedStagedPage,
    RememberedUnitContributionsText,
    StagedPageReuse,
    WorkRootLayout,
)
from .worker_protocol import (
    StagedPageContributionWire,
    UnitContributionManifestWire,
    WorkerResultWire,
    page_sharing_context,
    read_unit_manifest,
)


def finalize_pages_and_write_aggregates(
    *,
    layout: WorkRootLayout,
    command: StageCommand,
    build_plan: EffectiveBuildPlan,
    diagnostics: tuple[Any, ...],
    provider_snapshot: ProviderSnapshotDocumentV1,
    worker_results: tuple[WorkerResultWire, ...],
    retained_unit_manifests: tuple[UnitContributionManifestWire, ...] = (),
    owned_units: tuple[OwnedUnit, ...] | None = None,
    claims: tuple[DestinationClaim, ...] | None = None,
    build_cache: BuildCache | None = None,
    previous_memo: BuildMemo | None = None,
    memo: BuildMemo | None = None,
    seed_stage_root: Path | None = None,
    page_reuse: Mapping[str, StagedPageReuse] | None = None,
) -> StageManifestV1:
    """Finalize worker outputs into public aggregates plus coordinator metadata.

    ``claims`` are the validated destination claims this build was staged
    against; without them, they are collected and validated here.
    ``previous_memo`` is the memo of the build that published the seed
    stage; ``memo`` receives this build's. ``page_reuse`` holds, by unit
    id, how the units run in this process staged their pages.
    """

    page_reuse = page_reuse or {}
    current_units = owned_units if owned_units is not None else build_owned_units(build_plan)
    unit_contribution_manifests = _load_unit_contribution_manifests(
        layout=layout,
        build_plan=build_plan,
        worker_results=worker_results,
        retained_unit_manifests=retained_unit_manifests,
        owned_units=current_units,
        previously_normalized=previous_memo.normalized_units if previous_memo is not None else {},
        normalized_units=memo.normalized_units if memo is not None else None,
        page_reuse=page_reuse,
    )
    if memo is not None:
        memo.staged_pages = _remembered_staged_pages(
            unit_contribution_manifests, page_reuse, previous_memo, memo
        )
    page_contributions = tuple(
        page for manifest in unit_contribution_manifests for page in manifest.pages
    )
    if claims is None:
        claims = collect_destination_claims(build_plan.site, build_plan.selected_versions, build_plan.snapshot_paths)
        validate_destination_claims(claims)
    reconcile_candidate_files(layout.next_stage_root, claims, page_contributions)
    redirects = _build_redirect_entries(build_plan)
    release_designations = build_release_designations(
        build_plan, unit_contribution_manifests, claims, redirects
    )
    component_front_matter_by_slug = {
        component.slug: build_component_front_matter(
            component, build_plan.selected_versions
        )
        for component in build_plan.site.components
    }
    _finalize_staged_pages(
        layout=layout,
        unit_contribution_manifests=unit_contribution_manifests,
        page_contributions=page_contributions,
        component_front_matter_by_slug=component_front_matter_by_slug,
        build_cache=build_cache,
        previous_memo=previous_memo,
        memo=memo,
        page_reuse=page_reuse,
    )
    data_files = _write_aggregate_files(
        layout=layout,
        build_plan=build_plan,
        diagnostics=diagnostics,
        provider_snapshot=provider_snapshot,
        page_contributions=page_contributions,
        unit_contribution_manifests=unit_contribution_manifests,
        owned_units=current_units,
        redirects=redirects,
        release_designations=release_designations,
        previous_memo=previous_memo,
        memo=memo,
        seed_stage_root=seed_stage_root,
    )
    manifest = StageManifestV1(
        schema_version=1,
        stage_layout_version=1,
        generated_at=datetime.now(UTC),
        command=command,
        front_matter_format="yaml",
        aggregate_format="json",
        roots=StageRoots(content="content", static="static", data="data"),
        data_files=data_files,
    )
    _write_json_file(layout.next_stage_root / "manifest.json", manifest)
    return manifest


def _finalize_staged_pages(
    *,
    layout: WorkRootLayout,
    unit_contribution_manifests: tuple[UnitContributionManifestWire, ...],
    page_contributions: tuple[StagedPageContributionWire, ...],
    component_front_matter_by_slug: Mapping[str, PipelineComponentFrontMatter],
    build_cache: BuildCache | None,
    previous_memo: BuildMemo | None = None,
    memo: BuildMemo | None = None,
    page_reuse: Mapping[str, StagedPageReuse] | None = None,
) -> None:
    translation_links = _translations_by_page(page_contributions)
    if memo is not None:
        memo.component_front_matter = component_front_matter_by_slug
        memo.translations = translation_links
    # Pages of a reused unit were seeded already finalized from the stage the
    # previous build published, and so were the pages a unit run linked from
    # it with their previous contribution; they stay as they are while the
    # other inputs of their front matter are unchanged.
    reused_unit_ids: set[str] = set()
    unchanged_slugs: set[str] = set()
    previous_translations: Mapping[tuple[str, str | None, str], object] = {}
    if previous_memo is not None and memo is not None:
        reused_unit_ids = {
            unit_id
            for unit_id, normalized in memo.normalized_units.items()
            if (previous := previous_memo.normalized_units.get(unit_id)) is not None
            and previous.manifest is normalized.manifest
        }
        unchanged_slugs = {
            slug
            for slug, component in component_front_matter_by_slug.items()
            if previous_memo.component_front_matter.get(slug) == component
        }
        previous_translations = previous_memo.translations
    for manifest in unit_contribution_manifests:
        reused = manifest.unit_id in reused_unit_ids
        unit_reuse = (page_reuse or {}).get(manifest.unit_id) if previous_memo is not None else None
        for contribution in manifest.pages:
            identity = _page_identity(contribution)
            translations = translation_links.get(identity)
            if (
                (reused or (unit_reuse is not None and _is_linked_page(unit_reuse, contribution)))
                and contribution.component_slug in unchanged_slugs
                and translations == previous_translations.get(identity)
            ):
                continue
            finalize_staged_page(
                staged_page_path=_normalized_stage_relative_path(
                    layout, contribution.stage_relative_path
                ),
                page=build_page_front_matter(
                    contribution=contribution,
                    translations=translations,
                ),
                component=component_front_matter_by_slug.get(contribution.component_slug),
                build_cache=build_cache,
                cache_partition=contribution.component_slug,
                cache_key=contribution.stage_relative_path,
            )


def _is_linked_page(reuse: StagedPageReuse, contribution: StagedPageContributionWire) -> bool:
    """Whether a unit run linked the page with its previous contribution."""

    prior = reuse.previous.get(contribution.stage_relative_path)
    return (
        prior is not None
        and prior.contribution is contribution
        and contribution.stage_relative_path in reuse.linked
    )


def _remembered_staged_pages(
    manifests: tuple[UnitContributionManifestWire, ...],
    page_reuse: Mapping[str, StagedPageReuse],
    previous_memo: BuildMemo | None,
    memo: BuildMemo,
) -> dict[str, dict[str, RememberedStagedPage]]:
    """Pair the pages each unit run staged with their normalized contributions.

    A retained unit keeps its remembered pages while its contributions are
    the previous build's.
    """

    remembered: dict[str, dict[str, RememberedStagedPage]] = {}
    for manifest in manifests:
        reuse = page_reuse.get(manifest.unit_id)
        if reuse is not None:
            remembered[manifest.unit_id] = {
                page.stage_relative_path: RememberedStagedPage(inputs, page)
                for page in manifest.pages
                if (inputs := reuse.staged.get(page.stage_relative_path)) is not None
            }
            continue
        if previous_memo is None:
            continue
        previous = previous_memo.normalized_units.get(manifest.unit_id)
        current = memo.normalized_units.get(manifest.unit_id)
        pages = previous_memo.staged_pages.get(manifest.unit_id)
        if pages and previous is not None and current is not None and previous.manifest is current.manifest:
            remembered[manifest.unit_id] = pages
    return remembered


def _translations_by_page(
    page_contributions: tuple[StagedPageContributionWire, ...],
) -> dict[tuple[str, str | None, str], list[TranslationLinkSummary]]:
    grouped: dict[tuple[str, str | None, str], list[StagedPageContributionWire]] = (
        defaultdict(list)
    )
    for contribution in page_contributions:
        if (
            contribution.translation_key is None
            or contribution.locale is None
            or contribution.public_url is None
        ):
            continue
        grouped[
            (
                contribution.component_slug,
                contribution.artifact_key,
                contribution.translation_key,
            )
        ].append(contribution)

    links_by_page: dict[tuple[str, str | None, str], list[TranslationLinkSummary]] = {}
    for group in grouped.values():
        links = [
            build_translation_link(contribution)
            for contribution in sorted(group, key=lambda item: item.locale or "")
        ]
        for contribution in group:
            links_by_page[_page_identity(contribution)] = [
                link for link in links if link.locale != contribution.locale
            ]
    return links_by_page


def _write_aggregate_files(
    *,
    layout: WorkRootLayout,
    build_plan: EffectiveBuildPlan,
    diagnostics: tuple[PipelineDiagnosticEntry, ...],
    provider_snapshot: ProviderSnapshotDocumentV1,
    page_contributions: tuple[StagedPageContributionWire, ...],
    unit_contribution_manifests: tuple[UnitContributionManifestWire, ...],
    owned_units: tuple[OwnedUnit, ...],
    redirects: list[RedirectAggregateEntry],
    release_designations: Mapping[tuple[str, str], ReleaseDesignations],
    previous_memo: BuildMemo | None = None,
    memo: BuildMemo | None = None,
    seed_stage_root: Path | None = None,
) -> StageDataFiles:
    """Write renderer-facing aggregates first, then private coordinator indexes."""

    data_root = layout.data_root
    # These files are the public renderer contract. They should describe the
    # already-selected site state without exposing coordinator-only internals.
    components_path = _write_items_file(
        data_root / "components.json", _build_components_entries(build_plan)
    )
    artifacts_path = _write_items_file(
        data_root / "artifacts.json",
        _build_artifacts_entries(build_plan, release_designations),
    )
    routes_path = _write_items_file(
        data_root / "routes.json", _build_route_entries(build_plan)
    )
    redirects_path = _write_items_file(data_root / "redirects.json", redirects)
    providers_path = (
        _write_items_file(
            data_root / "providers.json", _build_provider_entries(provider_snapshot)
        )
        if provider_snapshot.providers
        else None
    )

    releases = _build_release_entries(build_plan, page_contributions)
    candidates = _build_candidate_entries(build_plan)
    refs = _build_ref_entries(build_plan)
    translations = _build_translation_entries(page_contributions)
    compatibility = _build_compatibility_entries(build_plan)
    mounts = _build_mount_entries(build_plan)
    releases_path = (
        _write_items_file(data_root / "releases.json", releases) if releases else None
    )
    candidates_path = (
        _write_items_file(data_root / "candidates.json", candidates)
        if candidates
        else None
    )
    refs_path = _write_items_file(data_root / "refs.json", refs) if refs else None
    translations_path = (
        _write_items_file(data_root / "translations.json", translations)
        if translations
        else None
    )
    compatibility_path = (
        _write_items_file(data_root / "compatibility.json", compatibility)
        if compatibility
        else None
    )
    mounts_path = (
        _write_items_file(data_root / "mounts.json", mounts) if mounts else None
    )
    # One entry per page, written unit by unit as it is built.
    content_index_path = None
    if page_contributions:
        write_utf8_text_chunks(
            data_root / "content-index.json",
            _content_index_chunks(
                build_plan,
                unit_contribution_manifests,
                previous=previous_memo.content_index_texts if previous_memo is not None else {},
                remembered=memo.content_index_texts if memo is not None else None,
            ),
        )
        content_index_path = str(Path("data") / "content-index.json")

    # Diagnostics are emitted publicly only after stripping private workspace
    # and work-root details. Raw coordinator paths must never leak into the
    # renderer-facing stage contract.
    public_diagnostics = sanitize_public_diagnostics(
        diagnostics,
        workspace_root=build_plan.workspace_root,
        private_roots=(
            layout.work_root,
            layout.fragments_root,
            layout.units_root,
            layout.next_stage_root,
        ),
    )

    diagnostics_path = None
    if public_diagnostics:
        diagnostics_path = data_root / "diagnostics.json"
        _write_json_file(diagnostics_path, list(public_diagnostics))

    # These files are coordinator-only incremental metadata. Watch-mode reuse,
    # pruning, and ownership checks rely on them, but renderers should ignore
    # them completely.
    internal_data_root = data_root / "_pipeline"
    unit_contributions_path = internal_data_root / "unit-contributions.json"
    output_ownership_path = internal_data_root / "output-ownership.json"
    aggregate_dependencies_path = internal_data_root / "aggregate-dependencies.json"

    data_files = StageDataFiles(
        components=components_path,
        artifacts=artifacts_path,
        routes=routes_path,
        redirects=redirects_path,
        providers=providers_path,
        releases=releases_path,
        candidates=candidates_path,
        refs=refs_path,
        translations=translations_path,
        compatibility=compatibility_path,
        mounts=mounts_path,
        content_index=content_index_path,
        diagnostics=str(diagnostics_path.relative_to(layout.next_stage_root))
        if diagnostics_path is not None
        else None,
        unit_contributions=str(
            unit_contributions_path.relative_to(layout.next_stage_root)
        ),
        output_ownership=str(output_ownership_path.relative_to(layout.next_stage_root)),
        aggregate_dependencies=str(
            aggregate_dependencies_path.relative_to(layout.next_stage_root)
        ),
    )
    stage_relative_unit_contributions = unit_contributions_path.relative_to(layout.next_stage_root).as_posix()
    ranges: dict[str, tuple[object, int, int]] = {}
    with _previous_unit_contributions(
        previous_memo.unit_contributions_text if previous_memo is not None else None,
        seed_stage_root=seed_stage_root,
        stage_relative_path=stage_relative_unit_contributions,
    ) as previous:
        write_utf8_text_chunks(
            unit_contributions_path,
            _persisted_unit_contributions_chunks(
                unit_contribution_manifests, previous=previous, ranges=ranges
            ),
        )
    if memo is not None:
        memo.unit_contributions_text = RememberedUnitContributionsText(
            stage_relative_unit_contributions, _file_identity(unit_contributions_path), ranges
        )
    output_ownership = build_output_ownership_map(units=owned_units, data_files=data_files)
    _write_json_file(output_ownership_path, output_ownership)
    aggregate_dependencies = build_aggregate_dependency_map(units=owned_units, data_files=data_files)
    _write_json_file(aggregate_dependencies_path, aggregate_dependencies)
    if memo is not None:
        memo.incremental_state = RetainedStageIncrementalState(
            unit_contributions=PersistedUnitContributionsV1(units=unit_contribution_manifests),
            output_ownership=output_ownership,
            aggregate_dependencies=aggregate_dependencies,
        )
    return data_files


def _build_components_entries(
    build_plan: EffectiveBuildPlan,
) -> list[ComponentsDataEntry]:
    """Emit one component row per resolved component, enriched by selected contexts."""

    provider_keys_by_component: dict[str, set[str]] = defaultdict(set)
    for context in build_plan.selected_versions:
        if context.provider_record is not None:
            provider_keys_by_component[context.component_slug].add(
                context.provider_record.provider
            )
    entries = []
    for component in build_plan.site.components:
        component_front_matter = build_component_front_matter(
            component, build_plan.selected_versions
        )
        entries.append(
            ComponentsDataEntry(
                slug=component.slug,
                display_name=component_front_matter.display_name,
                latest_stable=component_front_matter.latest_stable,
                weight=component.authored.weight,
                group=component.authored.group,
                origin_key=component.publication.origin.key,
                publication=component_front_matter.publication,
                provider_keys=sorted(
                    provider_keys_by_component.get(component.slug) or ()
                )
                or None,
                artifacts=component_front_matter.artifacts,
            ),
        )
    return entries


def _build_artifacts_entries(
    build_plan: EffectiveBuildPlan,
    release_designations: Mapping[tuple[str, str], ReleaseDesignations],
) -> list[ArtifactsDataEntry]:
    selected_by_artifact: dict[tuple[str, str], list[SelectedVersionContext]] = (
        defaultdict(list)
    )
    for context in (build_plan.desired_versions or build_plan.selected_versions):
        if context.artifact_key is None:
            continue
        selected_by_artifact[(context.component_slug, context.artifact_key)].append(
            context
        )

    entries: list[ArtifactsDataEntry] = []
    for component in build_plan.site.components:
        component_contexts = [
            context
            for context in build_plan.selected_versions
            if context.component_slug == component.slug
        ]
        artifact_front_matter_by_key = {
            item.key: item
            for item in (
                build_component_front_matter(
                    component, tuple(component_contexts)
                ).artifacts
                or ()
            )
        }
        for artifact in component.artifacts:
            contexts = selected_by_artifact.get((component.slug, artifact.key), [])
            candidate_contexts = [
                context for context in contexts if context.kind is RecordKind.CANDIDATE
            ]
            named_refs = [
                context
                for context in contexts
                if context.kind
                in {RecordKind.NAMED_REF, RecordKind.LINE_HEAD, RecordKind.DEVELOPMENT}
            ]
            latest_candidate = _latest_candidate_summary(candidate_contexts)
            artifact_front_matter = artifact_front_matter_by_key.get(artifact.key)
            entries.append(
                ArtifactsDataEntry(
                    component_slug=component.slug,
                    key=artifact.key,
                    display_name=_artifact_display_name(artifact),
                    source_key=artifact.source_binding.key,
                    docs_root=_artifact_docs_root(artifact, build_plan.workspace_root),
                    provider_keys=sorted(
                        {
                            context.provider_record.provider
                            for context in contexts
                            if context.provider_record is not None
                        }
                    )
                    or None,
                    versioning=artifact.versioning,
                    latest_stable=artifact.lifecycle.latest_stable
                    if artifact.lifecycle is not None
                    else None,
                    release_designations=release_designations[(component.slug, artifact.key)],
                    latest_candidate=latest_candidate,
                    release_lines=artifact_front_matter.release_lines
                    if artifact_front_matter is not None
                    else None,
                    named_refs=[
                        _ref_entry(component, context) for context in named_refs
                    ]
                    or None,
                    support_status_vocabulary=artifact.support_status_vocabulary
                    or None,
                    support_policy_url=artifact.lifecycle.support_policy_url
                    if artifact.lifecycle is not None
                    else None,
                ),
            )
    return entries


def _build_route_entries(build_plan: EffectiveBuildPlan) -> list[RouteAggregateEntry]:
    origins_by_key = build_plan.site.origins
    component_by_slug = {
        component.slug: component for component in build_plan.site.components
    }
    entries: list[RouteAggregateEntry] = []
    for component in build_plan.site.components:
        publication = component.publication
        canonical_path = publication.canonical_path or publication.component_path
        entries.extend(
            [
                _route_entry(
                    component.slug,
                    publication.origin.key,
                    publication.origin.base_url,
                    publication.component_path,
                    section="component",
                    route_kind="published",
                    target_id=f"component:{component.slug}",
                    canonical=publication.component_path == canonical_path,
                ),
                _route_entry(
                    component.slug,
                    publication.origin.key,
                    publication.origin.base_url,
                    publication.development_path,
                    section="development",
                    route_kind="published",
                    target_id=f"development:{component.slug}",
                ),
                _route_entry(
                    component.slug,
                    publication.origin.key,
                    publication.origin.base_url,
                    publication.assets_path,
                    section="assets",
                    route_kind="published",
                    target_id=f"assets:{component.slug}",
                ),
            ],
        )
        if publication.docs_path != publication.development_path:
            entries.append(
                _route_entry(
                    component.slug,
                    publication.origin.key,
                    publication.origin.base_url,
                    publication.docs_path,
                    section="docs",
                    route_kind="published",
                    target_id=f"docs:{component.slug}",
                ),
            )
        for alias in publication.aliases:
            alias_origin = _required_origin(
                origins_by_key, alias.origin or publication.origin.key
            )
            entries.append(
                _route_entry(
                    component.slug,
                    alias_origin.key,
                    alias_origin.base_url,
                    alias.path,
                    target_id=f"route-alias:{component.slug}:{alias.path}",
                    canonical=(
                        alias_origin.key == publication.origin.key
                        and alias.path == canonical_path
                    ),
                    label=alias.label,
                    route_kind="alias",
                ),
            )
    entries = [entry for entry in entries if (
        not (entry.target_id or "").startswith(("development:", "docs:"))
        or publishes_family_path(
            component_by_slug[entry.component_slug].publication,
            (ctx for ctx in build_plan.selected_versions if ctx.component_slug == entry.component_slug),
            entry.path,
        )
    )]
    for context in (build_plan.desired_versions or build_plan.selected_versions):
        publication = component_by_slug[context.component_slug].publication
        entries.append(
            _route_entry(
                context.component_slug,
                publication.origin.key,
                publication.origin.base_url,
                public_path_for_context(publication=publication, context=context),
                artifact_key=context.artifact_key,
                section=context.kind.value,
                route_kind="context",
                target_id=target_id_for_context(context),
            ),
        )
    return entries


def _build_redirect_entries(
    build_plan: EffectiveBuildPlan,
) -> list[RedirectAggregateEntry]:
    origins_by_key = build_plan.site.origins
    component_by_slug = {
        component.slug: component for component in build_plan.site.components
    }
    routes_by_lookup_key, targets_by_reference = _build_redirect_resolution_index(
        build_plan
    )
    entries: list[RedirectAggregateEntry] = []
    for component in build_plan.site.components:
        for redirect in component.publication.redirects:
            source_origin_key = redirect.from_origin or component.publication.origin.key
            source_origin = _required_origin(origins_by_key, source_origin_key)
            entries.append(
                RedirectAggregateEntry(
                    from_url=f"{source_origin.base_url.rstrip('/')}{redirect.from_path}",
                    to_url=_resolve_redirect_target_url(
                        target=str(redirect.target),
                        source_origin_key=source_origin_key,
                        routes_by_lookup_key=routes_by_lookup_key,
                        targets_by_reference=targets_by_reference,
                        origins_by_key=origins_by_key,
                    ),
                    status=redirect.status or 302,
                    reason=redirect.reason,
                    source_kind="catalog",
                ),
            )
    for context in (build_plan.desired_versions or build_plan.selected_versions):
        if (
            context.kind is not RecordKind.RELEASED
            or context.withdrawal_behavior != "redirect"
            or context.redirect_target is None
        ):
            continue
        publication = component_by_slug[context.component_slug].publication
        origin = publication.origin
        entries.append(
            RedirectAggregateEntry(
                from_url=(
                    f"{origin.base_url.rstrip('/')}{public_path_for_context(publication, context)}"
                ),
                to_url=_resolve_redirect_target_url(
                    target=context.redirect_target,
                    source_origin_key=origin.key,
                    routes_by_lookup_key=routes_by_lookup_key,
                    targets_by_reference=targets_by_reference,
                    origins_by_key=origins_by_key,
                ),
                status=302,
                source_kind="withdrawal",
            ),
        )
    return entries


def _build_redirect_resolution_index(
    build_plan: EffectiveBuildPlan,
) -> tuple[dict[tuple[str, str], tuple[str, str]], dict[str, tuple[str, str]]]:
    routes_by_lookup_key: dict[tuple[str, str], tuple[str, str]] = {}
    targets_by_reference: dict[str, tuple[str, str]] = {}
    component_by_slug = {
        component.slug: component for component in build_plan.site.components
    }

    for component in build_plan.site.components:
        publication = component.publication
        _index_redirect_route(
            routes_by_lookup_key,
            origin_key=publication.origin.key,
            path_value=publication.component_path,
        )
        selected = tuple(ctx for ctx in build_plan.selected_versions if ctx.component_slug == component.slug)
        if publishes_family_path(publication, selected, publication.development_path):
            _index_redirect_route(
                routes_by_lookup_key,
                origin_key=publication.origin.key,
                path_value=publication.development_path,
            )
        _index_redirect_route(
            routes_by_lookup_key,
            origin_key=publication.origin.key,
            path_value=publication.assets_path,
        )
        if publication.docs_path != publication.development_path and publishes_family_path(publication, selected, publication.docs_path):
            _index_redirect_route(
                routes_by_lookup_key,
                origin_key=publication.origin.key,
                path_value=publication.docs_path,
            )
        for alias in publication.aliases:
            _index_redirect_route(
                routes_by_lookup_key,
                origin_key=alias.origin or publication.origin.key,
                path_value=alias.path,
            )
        targets_by_reference[f"component:{component.slug}"] = (
            _preferred_component_redirect_route(
                publication=publication,
                routes_by_lookup_key=routes_by_lookup_key,
            )
        )

    for context in build_plan.selected_versions:
        publication = component_by_slug[context.component_slug].publication
        resolved_route = (
            publication.origin.key,
            public_path_for_context(publication=publication, context=context),
        )
        _index_redirect_route(
            routes_by_lookup_key,
            origin_key=resolved_route[0],
            path_value=resolved_route[1],
        )
        if (
            context.kind is RecordKind.LINE_HEAD
            and context.artifact_key is not None
            and context.release_line is not None
        ):
            targets_by_reference[
                f"line:{context.component_slug}/{context.artifact_key}@{context.release_line}"
            ] = resolved_route
        if (
            context.kind is RecordKind.RELEASED
            and context.artifact_key is not None
            and context.version is not None
        ):
            targets_by_reference[
                f"release:{context.component_slug}/{context.artifact_key}@{context.version}"
            ] = resolved_route
    return routes_by_lookup_key, targets_by_reference


def _index_redirect_route(
    routes_by_lookup_key: dict[tuple[str, str], tuple[str, str]],
    *,
    origin_key: str,
    path_value: str,
) -> None:
    routes_by_lookup_key[(origin_key, path_value.lower())] = (origin_key, path_value)


def _preferred_component_redirect_route(
    *,
    publication: ResolvedPublicationPolicy,
    routes_by_lookup_key: dict[tuple[str, str], tuple[str, str]],
) -> tuple[str, str]:
    canonical_path = publication.canonical_path
    if canonical_path is not None:
        preferred_route = routes_by_lookup_key.get(
            (publication.origin.key, canonical_path.lower())
        )
        if preferred_route is not None:
            return preferred_route
    return (publication.origin.key, publication.component_path)


def _resolve_redirect_target_url(
    *,
    target: str,
    source_origin_key: str,
    routes_by_lookup_key: dict[tuple[str, str], tuple[str, str]],
    targets_by_reference: dict[str, tuple[str, str]],
    origins_by_key: Mapping[str, ResolvedOrigin],
) -> str:
    if target.startswith(("http://", "https://")):
        return target
    prefix, separator, payload = target.partition(":")
    resolved_route = (
        routes_by_lookup_key.get((source_origin_key, payload.lower()))
        if prefix == "route" and separator != ""
        else targets_by_reference.get(target)
    )
    if resolved_route is None:
        raise StageIntegrityError(
            f"Redirect target could not be resolved while writing aggregates: {target}"
        )
    origin_key, path_value = resolved_route
    origin = _required_origin(origins_by_key, origin_key)
    return f"{origin.base_url.rstrip('/')}{path_value}"


def _required_origin(
    origins_by_key: Mapping[str, ResolvedOrigin], origin_key: str
) -> ResolvedOrigin:
    try:
        return origins_by_key[origin_key]
    except KeyError as exc:
        raise StageIntegrityError(
            f"Unknown publication origin referenced by redirect: {origin_key}"
        ) from exc


def _build_provider_entries(
    provider_snapshot: ProviderSnapshotDocumentV1,
) -> list[ProvidersDataEntry]:
    return [
        ProvidersDataEntry(
            key=provider.key,
            type=str(provider.type),
            display_name=provider.display_name,
            base_url=provider.base_url,
            fetched_at=provider.fetched_at,
        )
        for provider in provider_snapshot.providers
    ]


def _build_release_entries(
    build_plan: EffectiveBuildPlan,
    page_contributions: tuple[StagedPageContributionWire, ...] = (),
) -> list[ReleaseAggregateEntry]:
    component_by_slug = {
        component.slug: component for component in build_plan.site.components
    }
    staged_pages = {
        (item.component_slug, item.artifact_key, item.public_path)
        for item in page_contributions
    }
    entries = []
    for context in build_plan.desired_versions or build_plan.selected_versions:
        if context.kind is not RecordKind.RELEASED or not context.identity_verified:
            continue
        record = context.provider_record
        artifact = _artifact_for_context(
            component_by_slug[context.component_slug], context
        )
        entries.append(
            ReleaseAggregateEntry(
                provider=record.provider if record else None,
                external_id=record.external_id if record else None,
                external_url=record.external_url if record else None,
                component_slug=context.component_slug,
                artifact_key=_required_context_artifact_key(context),
                version=_required_context_version(context),
                display_version=context.display_version,
                release_line=record.release_line if record else context.release_line,
                tag=context.tag,
                commit_sha=record.commit_sha if record else context.commit_sha,
                publication_state=context.publication_state,
                published_at=_parse_timestamp(record.published_at) if record else None,
                support_status=_support_status_for_context(artifact, context),
                support_window=_support_window_for_context(artifact, context),
                release_line_ancestors=list(context.release_line_ancestors),
                withdrawal_behavior=context.withdrawal_behavior,
                redirect_target=context.redirect_target,
                maturity=record.maturity if record else context.maturity,
                assets=list(record.assets) if record else None,
                urls=record.urls if record else None,
                release_notes=_release_notes_availability(
                    component_by_slug[context.component_slug], context, staged_pages
                ),
            )
        )
    return entries


def _release_notes_availability(
    component: ResolvedComponentConfig,
    context: SelectedVersionContext,
    staged_pages: set[tuple[str, str | None, str]],
) -> ReleaseNotesAvailability | None:
    """Only a reconciled page at the planned notes route counts as available."""

    notes = context.release_notes
    if notes is None or context.action is not ContextAction.DOCS:
        return None
    publication = component.publication
    context_path = public_path_for_context(publication, context)
    path = public_page_path(context_path, Path(notes.segment) / "index.md")
    if (context.component_slug, context.artifact_key, path) not in staged_pages:
        return None
    url = public_page_url(
        f"{publication.origin.base_url.rstrip('/')}{context_path}",
        path,
        route_base_path=context_path,
    )
    return ReleaseNotesAvailability(path=path, url=url) if url is not None else None


def _build_candidate_entries(
    build_plan: EffectiveBuildPlan,
) -> list[CandidateAggregateEntry]:
    entries = []
    for context in build_plan.selected_versions:
        if context.kind is not RecordKind.CANDIDATE:
            continue
        provider_record = _provider_record_for_context(context)
        entries.append(
            CandidateAggregateEntry(
                provider=provider_record.provider,
                external_id=provider_record.external_id,
                external_url=provider_record.external_url,
                component_slug=context.component_slug,
                artifact_key=_required_context_artifact_key(context),
                version=_required_context_version(context),
                display_version=provider_record.display_version,
                candidate_sequence=provider_record.candidate_sequence,
                commit_sha=provider_record.commit_sha,
                vote_status=provider_record.vote_status,
                release_line=provider_record.release_line,
                maturity=provider_record.maturity,
                created_at=_parse_timestamp(provider_record.created_at),
                published_at=_parse_timestamp(provider_record.published_at),
                assets=list(provider_record.assets)
                if provider_record.assets is not None
                else None,
            ),
        )
    return entries


def _build_ref_entries(build_plan: EffectiveBuildPlan) -> list[RefAggregateEntry]:
    component_by_slug = {
        component.slug: component for component in build_plan.site.components
    }
    entries = []
    for context in build_plan.selected_versions:
        if context.kind not in {
            RecordKind.NAMED_REF,
            RecordKind.LINE_HEAD,
            RecordKind.DEVELOPMENT,
        }:
            continue
        if context.artifact_key is None:
            continue
        entries.append(_ref_entry(component_by_slug[context.component_slug], context))
    return entries


def _ref_entry(
    component: ResolvedComponentConfig, context: SelectedVersionContext
) -> RefAggregateEntry:
    provider_record = context.provider_record
    return RefAggregateEntry(
        provider=provider_record.provider if provider_record else None,
        external_id=provider_record.external_id if provider_record else None,
        external_url=provider_record.external_url if provider_record else None,
        component_slug=context.component_slug,
        artifact_key=_required_context_artifact_key(context),
        ref=_required_context_ref(context),
        named_ref_key=context.named_ref_key,
        kind=context.kind,
        display_version=context.display_version,
        release_line=context.release_line,
        maturity=context.maturity,
    )


def _build_translation_entries(
    page_contributions: tuple[StagedPageContributionWire, ...],
) -> list[TranslationSetAggregateEntry]:
    groups: dict[tuple[str, str | None, str], list[StagedPageContributionWire]] = (
        defaultdict(list)
    )
    for contribution in page_contributions:
        if (
            contribution.translation_key is None
            or contribution.locale is None
            or contribution.public_url is None
        ):
            continue
        groups[
            (
                contribution.component_slug,
                contribution.artifact_key,
                contribution.translation_key,
            )
        ].append(contribution)
    entries = []
    for (component_slug, artifact_key, translation_key), group in sorted(
        groups.items()
    ):
        ordered_group = sorted(group, key=lambda item: item.locale or "")
        entries.append(
            TranslationSetAggregateEntry(
                component_slug=component_slug,
                artifact_key=artifact_key,
                translation_key=translation_key,
                entries=[build_translation_link(item) for item in ordered_group],
            ),
        )
    return entries


def _build_compatibility_entries(
    build_plan: EffectiveBuildPlan,
) -> list[CompatibilityAggregateEntry]:
    """Emit authored compatibility assertions without letting providers redefine them."""

    entries = []
    for component in build_plan.site.components:
        for assertion in component.authored.compatibility or ():
            entries.append(_compatibility_entry(component.slug, None, assertion))
        for artifact in component.artifacts:
            for assertion in _artifact_compatibility_entries(artifact):
                entries.append(
                    _compatibility_entry(component.slug, artifact.key, assertion)
                )
    return entries


def _build_mount_entries(build_plan: EffectiveBuildPlan) -> list[MountAggregateEntry]:
    entries = []
    for component in build_plan.site.components:
        for mount in component.authored.mounts or ():
            entries.append(_mount_entry(component.slug, None, mount))
        for artifact in component.artifacts:
            for mount in _artifact_mount_entries(artifact):
                entries.append(_mount_entry(component.slug, artifact.key, mount))
    return entries


def _build_content_index_entries(
    build_plan: EffectiveBuildPlan,
    page_contributions: tuple[StagedPageContributionWire, ...],
) -> list[ContentIndexEntry]:
    return list(_iter_content_index_entries(build_plan, page_contributions))


def _content_index_chunks(
    build_plan: EffectiveBuildPlan,
    manifests: tuple[UnitContributionManifestWire, ...],
    *,
    previous: Mapping[str, tuple[object, str]],
    remembered: dict[str, tuple[object, str]] | None,
) -> Iterator[str]:
    """The content index as ``_items_chunks`` formats it, one unit at a time.

    A unit whose manifest is the object an earlier build serialized reuses
    that build's text; entries depend on the page contributions only.
    """

    yield '{\n  "items": [\n'
    separator = ""
    for manifest in manifests:
        if not manifest.pages:
            continue
        prior = previous.get(manifest.unit_id)
        if prior is not None and prior[0] is manifest:
            text = prior[1]
        else:
            text = ",\n".join(
                _serialize_item(entry, indent="    ")
                for entry in _iter_content_index_entries(build_plan, manifest.pages)
            )
        if remembered is not None:
            remembered[manifest.unit_id] = (manifest, text)
        yield separator
        yield text
        separator = ",\n"
    yield "\n  ]\n}\n"


def _iter_content_index_entries(
    build_plan: EffectiveBuildPlan,
    page_contributions: tuple[StagedPageContributionWire, ...],
) -> Iterator[ContentIndexEntry]:
    for contribution in page_contributions:
        page_url = contribution.public_url or contribution.canonical_url
        if page_url is None:
            raise StageIntegrityError(
                f"Content index entry is missing a public URL: {contribution.stage_relative_path}"
            )
        provider_context = _provider_mapping(contribution.version_context)
        yield ContentIndexEntry(
                id=f"{contribution.component_slug}:{contribution.artifact_key or 'component'}:{contribution.public_path}",
                component_slug=contribution.component_slug,
                artifact_key=contribution.artifact_key,
                page_kind=contribution.page_kind,
                section=contribution.section,
                title=contribution.title
                or contribution.link_title
                or contribution.public_path,
                link_title=contribution.link_title,
                description=contribution.description,
                path=contribution.public_path,
                url=page_url,
                canonical_url=contribution.canonical_url,
                source=contribution.source,
                origin_key=contribution.origin_key,
                provider=(
                    provider_context.get("key")
                    if provider_context is not None
                    else None
                ),
                external_id=(
                    provider_context.get("externalId")
                    if provider_context is not None
                    else None
                ),
                locale=contribution.locale,
                default_locale=contribution.default_locale
                if contribution.locale is not None
                else None,
                translation_key=contribution.translation_key,
                version_kind=RecordKind(contribution.version_kind)
                if contribution.version_kind is not None
                else None,
                version_label=contribution.version,
            )


def _compatibility_entry(
    component_slug: str,
    artifact_key: str | None,
    assertion: CompatibilityAssertionConfig,
) -> CompatibilityAggregateEntry:
    subject_id = (
        assertion.subject_ref
        if artifact_key is None
        else f"artifact:{component_slug}:{artifact_key}:{assertion.subject_ref}"
    )
    target_id = (
        assertion.target_ref
        if artifact_key is None
        else f"artifact:{component_slug}:{artifact_key}:{assertion.target_ref}"
    )
    return CompatibilityAggregateEntry(
        subject_id=subject_id,
        target_id=target_id,
        relation=assertion.relation,
        scope=assertion.scope,
        confidence=assertion.confidence,
        notes=assertion.notes,
        evidence=None,
    )


def _mount_entry(
    component_slug: str, artifact_key: str | None, mount: MountConfig
) -> MountAggregateEntry:
    owner_id = mount.ownership or (
        f"artifact:{component_slug}:{artifact_key}"
        if artifact_key is not None
        else f"component:{component_slug}"
    )
    return MountAggregateEntry(
        mount_id=f"{owner_id}:{mount.mount_path}",
        owner_id=owner_id,
        kind=mount.kind,
        version_context=mount.version_scope,
        public_path=mount.mount_path,
        source_ref=mount.source,
        trust_class=mount.trust_class,
        index_behavior=mount.index_behavior,
        metadata=mount.metadata,
    )


def _latest_candidate_summary(
    contexts: list[SelectedVersionContext],
) -> LatestCandidateSummary | None:
    if not contexts:
        return None
    context = max(
        contexts,
        key=lambda item: (
            _provider_record_for_context(item).candidate_sequence or 0,
            item.version or "",
        ),
    )
    provider_record = _provider_record_for_context(context)
    return LatestCandidateSummary(
        version=_required_context_version(context),
        display_version=provider_record.display_version,
        candidate_sequence=provider_record.candidate_sequence,
        vote_status=provider_record.vote_status,
    )


def _artifact_for_context(
    component: ResolvedComponentConfig, context: SelectedVersionContext
) -> ResolvedArtifactConfig:
    for artifact in component.artifacts:
        if artifact.key == context.artifact_key:
            return artifact
    raise ValueError(
        f"Artifact {context.artifact_key} not found for component {component.slug}"
    )


def _support_status_for_context(
    artifact: ResolvedArtifactConfig, context: SelectedVersionContext
) -> str | None:
    provider_record = context.provider_record
    if artifact.lifecycle is None:
        return None
    for release in artifact.lifecycle.releases or ():
        if release.version == context.version and release.support_status is not None:
            return release.support_status
    for release_line in artifact.lifecycle.release_lines or ():
        if (
            provider_record is not None
            and release_line.key == provider_record.release_line
            and release_line.support_status is not None
        ):
            return release_line.support_status
    return None


def _support_window_for_context(
    artifact: ResolvedArtifactConfig, context: SelectedVersionContext
) -> SupportWindow | None:
    provider_record = context.provider_record
    if artifact.lifecycle is None:
        return None
    for release in artifact.lifecycle.releases or ():
        if release.version == context.version and release.support_window is not None:
            return release.support_window
    for release_line in artifact.lifecycle.release_lines or ():
        if (
            provider_record is not None
            and release_line.key == provider_record.release_line
            and release_line.support_window is not None
        ):
            return release_line.support_window
    return None


def _artifact_display_name(artifact: ResolvedArtifactConfig) -> str | None:
    return artifact.authored.display_name


def _artifact_docs_root(artifact: ResolvedArtifactConfig, workspace_root: Path) -> str:
    docs_root = cast(object, artifact.authored.docs_root)
    if isinstance(docs_root, Path):
        return docs_root.as_posix()
    if isinstance(docs_root, str):
        return docs_root
    if artifact.docs_root.is_relative_to(workspace_root):
        return artifact.docs_root.relative_to(workspace_root).as_posix()
    raise StageIntegrityError(
        f"Artifact docs root must remain repo-relative: {artifact.key}"
    )


def _artifact_compatibility_entries(
    artifact: ResolvedArtifactConfig,
) -> tuple[CompatibilityAssertionConfig, ...]:
    return tuple(artifact.binding.compatibility or ()) if artifact.binding else ()


def _artifact_mount_entries(
    artifact: ResolvedArtifactConfig,
) -> tuple[MountConfig, ...]:
    return tuple(artifact.binding.mounts or ()) if artifact.binding else ()


def _provider_record_for_context(
    context: SelectedVersionContext,
) -> IndexedProviderRecord:
    if context.provider_record is None:
        raise StageIntegrityError(
            f"Selected version context is missing provider metadata: {context.component_slug}:{context.artifact_key}"
        )
    return context.provider_record


def _required_context_version(context: SelectedVersionContext) -> str:
    if context.version is None:
        raise StageIntegrityError(
            f"Selected version context is missing version: {context.component_slug}:{context.artifact_key}"
        )
    return context.version


def _required_context_artifact_key(context: SelectedVersionContext) -> str:
    if context.artifact_key is None:
        raise StageIntegrityError(
            f"Selected version context is missing artifact key: {context.component_slug}:{context.kind.value}"
        )
    return context.artifact_key


def _required_context_ref(context: SelectedVersionContext) -> str:
    if context.ref is None:
        raise StageIntegrityError(
            f"Selected version context is missing ref: {context.component_slug}:{context.artifact_key}"
        )
    return context.ref


def _provider_mapping(
    version_context: dict[str, object] | None,
) -> dict[str, str] | None:
    if version_context is None:
        return None
    provider = version_context.get("provider")
    if not isinstance(provider, dict):
        return None
    normalized: dict[str, str] = {}
    for key, value in provider.items():
        if isinstance(key, str) and isinstance(value, str):
            normalized[key] = value
    return normalized or None


def _parse_timestamp(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _load_unit_contribution_manifests(
    *,
    layout: WorkRootLayout,
    build_plan: EffectiveBuildPlan,
    worker_results: tuple[WorkerResultWire, ...],
    retained_unit_manifests: tuple[UnitContributionManifestWire, ...],
    owned_units: tuple[OwnedUnit, ...] | None = None,
    previously_normalized: Mapping[str, NormalizedUnitManifest] | None = None,
    normalized_units: dict[str, NormalizedUnitManifest] | None = None,
    page_reuse: Mapping[str, StagedPageReuse] | None = None,
) -> tuple[UnitContributionManifestWire, ...]:
    manifests: list[UnitContributionManifestWire] = []
    seen_unit_ids: set[str] = set()
    sharing = page_sharing_context()
    source_index = build_page_source_index(
        build_plan, owned_units if owned_units is not None else build_owned_units(build_plan)
    )

    def normalization_inputs(unit_id: str) -> tuple[object, ...]:
        # Everything page normalization reads besides the manifest itself.
        return (source_index.get(unit_id), build_plan.workspace_root, frozenset(build_plan.site.sources))

    def record(manifest: UnitContributionManifestWire) -> None:
        _register_loaded_unit_manifest(seen_unit_ids=seen_unit_ids, manifest=manifest)
        manifests.append(manifest)
        if normalized_units is not None:
            normalized_units[manifest.unit_id] = NormalizedUnitManifest(
                normalization_inputs(manifest.unit_id), manifest
            )

    for manifest in retained_unit_manifests:
        prior = (previously_normalized or {}).get(manifest.unit_id)
        if (
            prior is not None
            and prior.inputs == normalization_inputs(manifest.unit_id)
            and prior.manifest == manifest
        ):
            record(prior.manifest)
            continue
        record(
            _normalize_unit_manifest(
                layout=layout,
                build_plan=build_plan,
                source_index=source_index,
                manifest=manifest,
            )
        )
    for result in worker_results:
        manifest_path = _validated_unit_manifest_path(layout=layout, result=result)
        if manifest_path is None:
            continue
        manifest = read_unit_manifest(manifest_path, context=sharing)
        _validate_manifest_matches_worker_result(result=result, manifest=manifest)
        # A page linked with its previous contribution normalizes to the
        # previous result while the normalization inputs are unchanged.
        reuse = (page_reuse or {}).get(manifest.unit_id)
        prior = (previously_normalized or {}).get(manifest.unit_id)
        reusable = (
            reuse
            if reuse is not None
            and reuse.linked
            and prior is not None
            and prior.inputs == normalization_inputs(manifest.unit_id)
            else None
        )
        record(
            _normalize_unit_manifest(
                layout=layout,
                build_plan=build_plan,
                source_index=source_index,
                manifest=manifest,
                page_reuse=reusable,
            )
        )
    return tuple(manifests)


def _normalize_unit_manifest(
    *,
    layout: WorkRootLayout,
    build_plan: EffectiveBuildPlan,
    source_index: Mapping[str, UnitPageSources],
    manifest: UnitContributionManifestWire,
    page_reuse: StagedPageReuse | None = None,
) -> UnitContributionManifestWire:
    """Normalize private worker paths before retaining metadata in the stage.

    A page ``page_reuse`` linked keeps its previous normalized contribution.
    """

    sources = source_index.get(manifest.unit_id)
    if sources is None:
        raise StageIntegrityError(f"Unknown page contribution unit: {manifest.unit_id}")
    return manifest.model_copy(
        update={
            "pages": tuple(
                _linked_page_contribution(layout, page_reuse, contribution)
                or _normalize_page_contribution(
                    layout=layout,
                    build_plan=build_plan,
                    sources=sources,
                    contribution=contribution,
                )
                for contribution in manifest.pages
            ),
        },
    )


def _linked_page_contribution(
    layout: WorkRootLayout,
    page_reuse: StagedPageReuse | None,
    contribution: StagedPageContributionWire,
) -> StagedPageContributionWire | None:
    if page_reuse is None:
        return None
    try:
        stage_relative_path = Path(contribution.stage_relative_path).relative_to(layout.next_stage_root).as_posix()
    except ValueError:
        return None
    if stage_relative_path not in page_reuse.linked:
        return None
    prior = page_reuse.previous.get(stage_relative_path)
    return prior.contribution if prior is not None else None


def _validate_manifest_matches_worker_result(
    *, result: WorkerResultWire, manifest: UnitContributionManifestWire
) -> None:
    if manifest.unit_id != result.unit_id:
        raise StageIntegrityError(
            "Worker contribution manifest unit id does not match the worker result: "
            f"expected {result.unit_id!r}, got {manifest.unit_id!r}"
        )


def _register_loaded_unit_manifest(
    *, seen_unit_ids: set[str], manifest: UnitContributionManifestWire
) -> None:
    if manifest.unit_id in seen_unit_ids:
        raise StageIntegrityError(
            f"Duplicate worker contribution manifest for unit {manifest.unit_id!r}"
        )
    seen_unit_ids.add(manifest.unit_id)


def _normalize_page_contribution(
    *,
    layout: WorkRootLayout,
    build_plan: EffectiveBuildPlan,
    sources: UnitPageSources,
    contribution: StagedPageContributionWire,
) -> StagedPageContributionWire:
    stage_relative_path = contribution.stage_relative_path
    try:
        if Path(stage_relative_path).is_absolute():
            stage_relative_path = Path(stage_relative_path).relative_to(layout.next_stage_root).as_posix()
        validate_stage_relative_path(stage_relative_path)
    except ValueError as exc:
        raise StageIntegrityError("Invalid page contribution destination") from exc
    normalized_source_path = public_source_path(
        source_path=contribution.source_path,
        workspace_root=build_plan.workspace_root,
    )
    return contribution.model_copy(
        update={
            "stage_relative_path": stage_relative_path,
            "source_path": normalized_source_path,
            "source": page_source_provenance(
                build_plan=build_plan,
                sources=sources,
                contribution=contribution.model_copy(update={"stage_relative_path": stage_relative_path}),
            ),
        },
    )



def _validated_unit_manifest_path(
    layout: WorkRootLayout, result: WorkerResultWire
) -> Path | None:
    manifest_path_value = result.contribution_files.unit_manifest
    if manifest_path_value is None:
        return None

    raw_manifest_path = Path(manifest_path_value)
    if raw_manifest_path.is_symlink():
        raise StageIntegrityError(
            f"Worker contribution manifest must be one normal file: {raw_manifest_path}"
        )

    fragments_root = layout.fragments_root.resolve(strict=False)
    expected_path = (
        layout.fragments_root / f"{result.unit_id.replace(':', '_')}.json"
    ).resolve(strict=False)
    manifest_path = raw_manifest_path.resolve(strict=False)
    if manifest_path != expected_path:
        raise StageIntegrityError(
            "Worker contribution manifest path does not match the coordinator-owned location: "
            f"{manifest_path}",
        )
    if not manifest_path.is_relative_to(fragments_root):
        raise StageIntegrityError(
            f"Worker contribution manifest escapes the private fragment root: {manifest_path}"
        )
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise StageIntegrityError(
            f"Worker contribution manifest must be one normal file: {manifest_path}"
        )
    return manifest_path


def _page_identity(
    contribution: StagedPageContributionWire,
) -> tuple[str, str | None, str]:
    return (
        contribution.component_slug,
        contribution.artifact_key,
        contribution.stage_relative_path,
    )


def _normalized_stage_relative_path(
    layout: WorkRootLayout, stage_relative_path: str
) -> Path:
    return layout.next_stage_root / stage_relative_path


def _route_entry(
    component_slug: str,
    origin_key: str,
    base_url: str,
    path_value: str,
    *,
    artifact_key: str | None = None,
    section: str | None = None,
    target_id: str | None = None,
    canonical: bool | None = None,
    label: str | None = None,
    route_kind: str | None = None,
) -> RouteAggregateEntry:
    return RouteAggregateEntry(
        origin_key=origin_key,
        base_url=base_url,
        path=path_value,
        url=f"{base_url.rstrip('/')}{path_value}",
        component_slug=component_slug,
        artifact_key=artifact_key,
        section=section,
        canonical=canonical,
        route_kind=route_kind or section,
        target_id=target_id,
        label=label,
    )


def _write_items_file(path: Path, items: Iterable[Any]) -> str:
    write_utf8_text_chunks(path, _items_chunks(items))
    return str(Path("data") / path.name)


def _items_chunks(items: Iterable[Any]) -> Iterator[str]:
    """``{"items": [...]}`` as ``_write_json_file`` formats it, one item at a time."""

    yield '{\n  "items": [\n'
    separator = ""
    for item in items:
        yield separator
        yield _serialize_item(item, indent="    ")
        separator = ",\n"
    yield "\n  ]\n}\n"


class _PreviousUnitTexts:
    """Units' serialized records in the unit contributions file of the seed stage."""

    def __init__(self, handle: BinaryIO, ranges: Mapping[str, tuple[object, int, int]]) -> None:
        self._handle = handle
        self._ranges = ranges

    def text(self, unit: UnitContributionManifestWire) -> str | None:
        """Return the unit's text when this record was serialized there."""

        prior = self._ranges.get(unit.unit_id)
        if prior is None or prior[0] is not unit:
            return None
        self._handle.seek(prior[1])
        data = self._handle.read(prior[2] - prior[1])
        return data.decode("utf-8") if len(data) == prior[2] - prior[1] else None


@contextmanager
def _previous_unit_contributions(
    remembered: RememberedUnitContributionsText | None,
    *,
    seed_stage_root: Path | None,
    stage_relative_path: str,
) -> Iterator[_PreviousUnitTexts | None]:
    """Open the seed stage's unit contributions file when it is still the file
    the previous build wrote, with the same name and status."""

    if (
        remembered is None
        or seed_stage_root is None
        or remembered.stage_relative_path != stage_relative_path
    ):
        yield None
        return
    path = seed_stage_root / stage_relative_path
    try:
        handle = path.open("rb")
    except OSError:
        yield None
        return
    with handle:
        try:
            status = os.fstat(handle.fileno())
        except OSError:
            yield None
            return
        if (
            not stat.S_ISREG(status.st_mode)
            or _status_identity(status) != remembered.file_status
            or path_resolves_through_symlink(path)
        ):
            yield None
            return
        yield _PreviousUnitTexts(handle, remembered.ranges)


def _file_identity(path: Path) -> tuple[int, int, int, int]:
    return _status_identity(path.stat())


def _status_identity(status: os.stat_result) -> tuple[int, int, int, int]:
    return (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)


def _persisted_unit_contributions_chunks(
    units: tuple[UnitContributionManifestWire, ...],
    *,
    previous: _PreviousUnitTexts | None = None,
    ranges: dict[str, tuple[object, int, int]] | None = None,
) -> Iterator[str]:
    """The indented model dump of ``PersistedUnitContributionsV1``, one unit at a time.

    A unit whose record ``previous`` holds reuses that text. ``ranges``
    receives each unit's record and byte range in the output.
    """

    skeleton = PersistedUnitContributionsV1(units=()).model_dump_json(
        indent=2, exclude_none=True, by_alias=True
    )
    head, empty_units, tail = skeleton.partition('"units": []')
    if not units or not empty_units:
        yield _json_model_text(PersistedUnitContributionsV1(units=units)) + "\n"
        return
    opening = head + '"units": [\n'
    position = len(opening.encode("utf-8"))
    yield opening
    separator = ""
    for unit in units:
        yield separator
        position += len(separator)
        text = previous.text(unit) if previous is not None else None
        if text is None:
            text = _serialize_item(unit, indent="    ")
        size = len(text) if text.isascii() else len(text.encode("utf-8"))
        if ranges is not None:
            ranges[unit.unit_id] = (unit, position, position + size)
        yield text
        position += size
        separator = ",\n"
    yield "\n  ]" + tail + "\n"


def _json_model_text(value: Any) -> str:
    return str(value.model_dump_json(indent=2, exclude_none=True, by_alias=True))


def _write_json_file(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if hasattr(value, "model_dump_json"):
        serialized = _json_model_text(value)
    elif isinstance(value, dict) and "items" in value:
        serialized = "".join(_items_chunks(value["items"])).removesuffix("\n")
    else:
        serialized = (
            "[\n"
            + ",\n".join(_serialize_item(item, indent="") for item in value)
            + "\n]"
        )
    write_utf8_text_file(path, serialized + "\n")


def _serialize_item(item: Any, *, indent: str) -> str:
    if hasattr(item, "model_dump_json"):
        try:
            text = item.model_dump_json(indent=2, exclude_none=True, by_alias=True)
        except TypeError:
            text = item.model_dump_json(indent=2, exclude_none=True)
    elif hasattr(item, "model_dump"):
        import json

        text = json.dumps(
            item.model_dump(mode="json", exclude_none=True, by_alias=True),
            indent=2,
            ensure_ascii=False,
        )
    else:
        import json

        text = json.dumps(item, indent=2, ensure_ascii=False)
    return "\n".join(f"{indent}{line}" for line in text.splitlines())
