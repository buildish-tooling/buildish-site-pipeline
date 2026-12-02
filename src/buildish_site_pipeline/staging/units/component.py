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

"""Worker for per-component pages, assets, and selected version contexts."""

from __future__ import annotations

import os
import stat
import time

import frontmatter
from buildish_site_pipeline.content_scope import context_exclusions
from pathlib import Path

from ..destination_claims import validate_component_worker_claims
from ..front_matter import (
    authored_link_title,
    detect_locale,
    effective_page_description,
    effective_page_title,
    extract_page_translation_key,
    is_page_path,
    public_page_path,
    public_page_url,
    stage_authored_page,
)
from ..file_writes import copy_file_replacing
from ..source_tree import iter_source_tree_files
from ..types import StagedPageInputs, StagedPageReuse
from ..worker_protocol import (
    ContributionFileRefs,
    LocalizationWire,
    PagePublicationWire,
    StagedPageContributionWire,
    UnitContributionManifestWire,
    WorkerOutputStats,
    WorkerResultWire,
    WorkerSpecWire,
    write_unit_manifest,
)


# Covers coarse file-system timestamps and the kernel's coarse clock.
_SETTLED_NS = 2_000_000_000


def run_component_unit(
    spec: WorkerSpecWire, page_reuse: StagedPageReuse | None = None
) -> WorkerResultWire:
    """Stage one component subtree and emit page contribution fragments.

    ``page_reuse``, for a run in the coordinator's process, lets pages
    whose source and staging context are unchanged be linked from the seed
    stage; see ``StagedPageReuse``.
    """

    validate_component_worker_claims(spec)
    files_written = 0
    page_files_written = 0
    asset_files_written = 0
    page_contributions: list[StagedPageContributionWire] = []

    if (
        spec.component_pages_source is not None
        and spec.component_pages_stage_root is not None
        and spec.component_publication is not None
    ):
        contributions, written = _stage_pages_tree(
            source_root=Path(spec.component_pages_source),
            snapshot_paths=spec.snapshot_paths,
            destination_root=Path(spec.component_pages_stage_root),
            base_publication=spec.component_publication,
            component_slug=spec.component_slug or "",
            artifact_key=None,
            section="component",
            page_kind="component-page",
            version_context=None,
            record_kind=None,
            version_ref=None,
            version=None,
            localization=spec.localization,
            page_reuse=page_reuse,
        )
        page_contributions.extend(contributions)
        files_written += written[0]
        page_files_written += written[1]

    if (
        spec.component_assets_source is not None
        and spec.component_assets_stage_root is not None
    ):
        written_assets = _copy_tree(
            Path(spec.component_assets_source), Path(spec.component_assets_stage_root), snapshot_paths=spec.snapshot_paths
        )
        files_written += written_assets
        asset_files_written += written_assets

    for index, context in enumerate(spec.contexts):
        docs_source = context.source_docs_root
        if context.action == "notice":
            generated = Path(spec.fragment_path).parent / "notices" / str(index)
            generated.mkdir(parents=True, exist_ok=True)
            body = "This release has been withdrawn."
            if context.notice_text:
                body += "\n\n" + context.notice_text
            (generated / "index.md").write_text(frontmatter.dumps(frontmatter.Post(body, title=f"Release {context.version} withdrawn")) + "\n", encoding="utf-8")
            docs_source = str(generated)
        if docs_source is not None:
            contributions, written = _stage_pages_tree(
                source_root=Path(docs_source),
                snapshot_paths=spec.snapshot_paths,
                exclusions=context.source_exclusions or context_exclusions(context.record_kind),
                destination_root=Path(context.content_stage_root),
                base_publication=context.publication,
                component_slug=spec.component_slug or "",
                artifact_key=context.artifact_key,
                section=context.section,
                page_kind="withdrawal-notice" if context.action == "notice" else context.page_kind,
                version_context=context.version_context,
                record_kind=context.record_kind,
                version_ref=context.version_ref,
                version=context.version,
                localization=spec.localization,
                page_reuse=page_reuse,
            )
            if context.action == "notice":
                contributions = [item.model_copy(update={"source_path": None}) for item in contributions]
            page_contributions.extend(contributions)
            files_written += written[0]
            page_files_written += written[1]
        if context.action == "docs" and context.release_notes_text is not None:
            generated = Path(spec.fragment_path).parent / "release-notes" / str(index)
            page = generated / str(context.release_notes_segment) / "index.md"
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text(frontmatter.dumps(frontmatter.Post(context.release_notes_text, title=context.release_notes_title)) + "\n", encoding="utf-8")
            contributions, written = _stage_pages_tree(
                source_root=generated,
                destination_root=Path(context.content_stage_root),
                base_publication=context.publication,
                component_slug=spec.component_slug or "",
                artifact_key=context.artifact_key,
                section=context.section,
                page_kind="release-notes",
                version_context=context.version_context,
                record_kind=context.record_kind,
                version_ref=context.version_ref,
                version=context.version,
                localization=spec.localization,
            )
            page_contributions.extend(item.model_copy(update={"source_path": None}) for item in contributions)
            files_written += written[0]
            page_files_written += written[1]
        if context.source_assets_root is not None:
            written_assets = _copy_tree(
                Path(context.source_assets_root), Path(context.static_stage_root), exclusions=context.source_exclusions or context_exclusions(context.record_kind), snapshot_paths=spec.snapshot_paths
            )
            files_written += written_assets
            asset_files_written += written_assets

    contribution_files = ContributionFileRefs(unit_manifest=spec.fragment_path)
    write_unit_manifest(
        Path(spec.fragment_path),
        UnitContributionManifestWire(
            unit_id=spec.unit_id, pages=tuple(page_contributions)
        ),
    )
    return WorkerResultWire(
        unit_id=spec.unit_id,
        output_stats=WorkerOutputStats(
            files_written=files_written,
            page_files_written=page_files_written,
            asset_files_written=asset_files_written,
        ),
        contribution_files=contribution_files,
        stage_meta=spec.stage_meta,
    )


def _stage_pages_tree(
    *,
    source_root: Path,
    destination_root: Path,
    base_publication: PagePublicationWire,
    component_slug: str,
    artifact_key: str | None,
    section: str,
    page_kind: str,
    version_context: dict[str, object] | None,
    record_kind: str | None,
    version_ref: str | None,
    version: str | None,
    localization: LocalizationWire | None,
    exclusions: tuple[str, ...] = (".git",),
    snapshot_paths: tuple[str, ...] = (),
    page_reuse: StagedPageReuse | None = None,
) -> tuple[list[StagedPageContributionWire], tuple[int, int]]:
    contributions: list[StagedPageContributionWire] = []
    files_written = 0
    page_files_written = 0
    staging_context = (
        source_root.as_posix(),
        exclusions,
        base_publication,
        component_slug,
        artifact_key,
        section,
        page_kind,
        version_context,
        record_kind,
        version_ref,
        version,
        localization,
    )
    # Whether each remembered page's staging context equals this one, by identity.
    context_matches: dict[int, tuple[object, bool]] = {}
    for source_path, relative_path in iter_source_tree_files(source_root=source_root, exclusions=exclusions, snapshot_paths=snapshot_paths):
        destination_path = destination_root / relative_path
        if not is_page_path(source_path):
            destination_path.parent.mkdir(parents=True, exist_ok=True)
            copy_file_replacing(source_path, destination_path)
            files_written += 1
            continue
        inputs: StagedPageInputs | None = None
        stage_relative_path = ""
        if page_reuse is not None:
            stage_relative_path = destination_path.relative_to(page_reuse.stage_root).as_posix()
            inputs = _staged_page_inputs(source_path, relative_path.as_posix(), staging_context)
            linked = (
                _linked_page(page_reuse, stage_relative_path, destination_path, inputs, context_matches)
                if inputs is not None
                else None
            )
            if linked is not None:
                contributions.append(linked)
                _remember_staged_page(page_reuse, stage_relative_path, inputs)
                files_written += 1
                page_files_written += 1
                continue
        locale, default_locale, routed_relative_path = detect_locale(
            relative_path, localization
        )
        public_path = public_page_path(base_publication.path, routed_relative_path)
        public_url = public_page_url(
            base_publication.url, public_path, route_base_path=base_publication.path
        )
        staged_page = stage_authored_page(
            source_path=source_path,
            destination_path=destination_path,
            namespace=None,
            finalized_later=True,
        )
        contributions.append(
            StagedPageContributionWire(
                stage_relative_path=destination_path.as_posix(),
                component_slug=component_slug,
                artifact_key=artifact_key,
                section=section,
                page_kind=page_kind,
                public_path=public_path,
                public_url=public_url,
                component_path=base_publication.component_path,
                component_url=base_publication.component_url,
                origin_key=base_publication.origin_key,
                version_context=version_context,
                version_kind=record_kind,
                version_ref=version_ref,
                version=version,
                locale=locale,
                default_locale=default_locale,
                translation_key=extract_page_translation_key(
                    staged_page.authored_metadata
                ),
                title=effective_page_title(staged_page),
                link_title=authored_link_title(staged_page.authored_metadata),
                description=effective_page_description(staged_page),
                derived_title=staged_page.derived_metadata.title,
                derived_description=staged_page.derived_metadata.description,
                source_path=source_path.as_posix(),
                canonical_url=public_url,
            ),
        )
        if page_reuse is not None:
            _remember_staged_page(page_reuse, stage_relative_path, inputs)
        files_written += 1
        page_files_written += 1
    return contributions, (files_written, page_files_written)


def _staged_page_inputs(
    source_path: Path, relative_path: str, staging_context: tuple[object, ...]
) -> StagedPageInputs | None:
    try:
        status = source_path.stat()
    except OSError:
        return None
    return StagedPageInputs(
        source_path=source_path.as_posix(),
        relative_path=relative_path,
        file_status=(
            status.st_dev,
            status.st_ino,
            status.st_size,
            status.st_mtime_ns,
            status.st_ctime_ns,
        ),
        context=staging_context,
    )


def _remember_staged_page(
    page_reuse: StagedPageReuse, stage_relative_path: str, inputs: StagedPageInputs | None
) -> None:
    # A file changed within the timestamp granularity could change again
    # without changing its status, so only settled files are remembered.
    if inputs is not None and time.time_ns() - max(inputs.file_status[3:]) > _SETTLED_NS:
        page_reuse.staged[stage_relative_path] = inputs


def _linked_page(
    page_reuse: StagedPageReuse,
    stage_relative_path: str,
    destination_path: Path,
    inputs: StagedPageInputs,
    context_matches: dict[int, tuple[object, bool]],
) -> StagedPageContributionWire | None:
    """Link a page staged from the same inputs from the seed stage, and
    return the contribution staging it would emit."""

    seed_stage_root = page_reuse.seed_stage_root
    prior = page_reuse.previous.get(stage_relative_path)
    if seed_stage_root is None or prior is None:
        return None
    if (
        prior.inputs.source_path != inputs.source_path
        or prior.inputs.relative_path != inputs.relative_path
        or prior.inputs.file_status != inputs.file_status
    ):
        return None
    match = context_matches.get(id(prior.inputs.context))
    if match is None or match[0] is not prior.inputs.context:
        match = (prior.inputs.context, prior.inputs.context == inputs.context)
        context_matches[id(prior.inputs.context)] = match
    if not match[1]:
        return None
    seeded = seed_stage_root / stage_relative_path
    try:
        if not stat.S_ISREG(seeded.lstat().st_mode):
            return None
    except OSError:
        return None
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        destination_path.unlink(missing_ok=True)
        os.link(seeded, destination_path, follow_symlinks=False)
    except OSError:
        copy_file_replacing(seeded, destination_path)
    page_reuse.linked.add(stage_relative_path)
    # Normalization only rewrites these fields of what staging emits.
    return prior.contribution.model_copy(
        update={
            "stage_relative_path": destination_path.as_posix(),
            "source_path": inputs.source_path,
            "source": None,
        }
    )



def _copy_tree(source_root: Path, target_root: Path, *, exclusions: tuple[str, ...] = (".git",), snapshot_paths: tuple[str, ...] = ()) -> int:
    count = 0
    for source_path, relative_path in iter_source_tree_files(source_root=source_root, exclusions=exclusions, snapshot_paths=snapshot_paths):
        destination_path = target_root / relative_path
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        copy_file_replacing(source_path, destination_path)
        count += 1
    return count
