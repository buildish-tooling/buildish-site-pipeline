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

"""Shared page inventory builder and low-level authored-page validations."""

from __future__ import annotations

import os
import stat
import time
from dataclasses import replace

from buildish_site_pipeline.build_cache import SITE_PARTITION, BuildCache
from buildish_site_pipeline.content_scope import context_exclusions

from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path

from buildish_site_pipeline.models.enums import (
    DiagnosticSeverity,
    MaterializationInputKind,
    MaterializationStatus,
)
from buildish_site_pipeline.models.emitted.planning_stage_contract import PipelineDiagnosticEntry
from buildish_site_pipeline.page_support import is_supported_page_path
from buildish_site_pipeline.planning.types import (
    LocalInputIdentity,
    PlanningEvaluation,
    ResolvedLocalInput,
    ResolvedLocalizationPolicy,
    SelectedVersionContext,
)
from buildish_site_pipeline.staging.front_matter import detect_locale
from buildish_site_pipeline.staging.publication_paths import public_path_for_context

from . import diagnostic_codes
from .collector import DiagnosticCollector
from .limits import content_index_limit
from .link_references import extract_link_references
from .page_scan_cache import reuse_scan_record, scan_page_text_keyed
from .page_scan_record import PageScanRecord
from .types import (
    EvaluationMemo,
    ExtractedLinkReference,
    InventoryPage,
    PageInventory,
    ReleaseNotesInventory,
    RememberedPageScan,
    RememberedRootPage,
    RememberedRootScan,
    ValidatedReleaseNotes,
)

# Covers coarse file-system timestamps and the kernel's coarse clock.
_SETTLED_NS = 2_000_000_000
# Even while changes are reported, every page root is walked at least this
# often, which bounds how long a change a watcher missed goes unseen.
_FULL_SCAN_INTERVAL_NS = 60_000_000_000

_PAGE_INPUT_KINDS = {
    MaterializationInputKind.SITE_PAGES,
    MaterializationInputKind.DEVELOPMENT,
    MaterializationInputKind.LINE_HEAD,
    MaterializationInputKind.RELEASED,
    MaterializationInputKind.CANDIDATE,
    MaterializationInputKind.NAMED_REF,
}


@dataclass(frozen=True, slots=True)
class _PageRootContext:
    root: Path
    input_id: str
    component_slug: str | None
    artifact_key: str | None
    base_public_path: str
    localization: ResolvedLocalizationPolicy | None
    exclusions: tuple[str, ...] = (".git",)
    excluded_files: tuple[Path, ...] = ()


def validate_page_scan(
    planning: PlanningEvaluation,
    collector: DiagnosticCollector,
    *,
    release_notes: ReleaseNotesInventory | None = None,
    build_cache: BuildCache | None = None,
    memo: EvaluationMemo | None = None,
) -> PageInventory:
    """Build the shared page inventory and emit basic authored-page diagnostics.

    With a ``memo``, a page whose file status is unchanged since an earlier
    scan in this process reuses that scan's record instead of being read.
    When the memo knows every change since its last scan, a page root that
    no change touched reuses that scan's result without being walked; see
    ``_reusable_root_scan``. A root that changes touched only in files
    scans just those files; see ``_updated_root_scan``. Otherwise, and at
    least every ``_FULL_SCAN_INTERVAL_NS``, every root is walked.
    """

    cache = build_cache if build_cache is not None else BuildCache.disabled()
    stop_after = content_index_limit() + 1
    pages: list[InventoryPage] = []
    full_scan = memo is None or not memo.changes_known or (
        time.monotonic_ns() - memo.last_full_scan_ns >= _FULL_SCAN_INTERVAL_NS
    )
    root_scans: dict[str, RememberedRootScan] = {}
    complete = True
    for context in _page_root_contexts(planning):
        root_key = str(context.root)
        reused = (
            _reusable_root_scan(context, memo, root_key)
            if memo is not None and not full_scan
            else None
        )
        if reused is not None and len(reused.pages) < stop_after - len(pages):
            collector.extend(reused.diagnostics)
            partition = context.component_slug or SITE_PARTITION
            for record, key in reused.records:
                reuse_scan_record(record, key=key, cache=cache, partition=partition)
            pages.extend(reused.pages)
            root_scans[root_key] = reused
            continue
        max_pages = stop_after - len(pages)
        updated = (
            _updated_root_scan(
                context, memo, root_key, collector=collector, cache=cache, max_pages=max_pages
            )
            if memo is not None and not full_scan
            else None
        )
        if updated is not None:
            pages.extend(updated.pages)
            root_scans[root_key] = updated
            continue
        mark = collector.mark()
        records: list[tuple[PageScanRecord, str | None]] = []
        entries = _ScannedEntries()
        root_pages = _scan_page_root(
            context=context,
            collector=collector,
            max_pages=max_pages,
            cache=cache,
            remembered=memo.page_scans if memo is not None else None,
            records=records,
            scanned=entries,
        )
        pages.extend(root_pages)
        if len(pages) >= stop_after:
            complete = False
            break
        root_scans[root_key] = RememberedRootScan(
            context,
            tuple(root_pages),
            collector.added_since(mark),
            tuple(records),
            entries.pages if entries.complete else None,
        )
    if memo is not None:
        memo.root_scans = root_scans
        memo.changes_known = complete
        memo.changed_paths.clear()
        if full_scan:
            memo.last_full_scan_ns = time.monotonic_ns()
    if not complete:
        return PageInventory(pages=tuple(pages), complete=False)
    for item in release_notes.items if release_notes is not None else ():
        pages.append(_release_notes_page(planning, item))
        if len(pages) >= stop_after:
            return PageInventory(pages=tuple(pages), complete=False)
    return PageInventory(pages=tuple(pages))


def _reusable_root_scan(
    context: _PageRootContext, memo: EvaluationMemo, root_key: str
) -> RememberedRootScan | None:
    """Return a root's last scan when no reported change can affect it.

    The root must be below a watched root, no changed path may be the root,
    within it or one of its ancestors, and its context must be unchanged.
    Paths are compared resolved, as the watcher reports them.
    """

    prior = memo.root_scans.get(root_key)
    if prior is None or prior.context != context:
        return None
    root_real = os.path.realpath(context.root)
    if not any(_is_contained(root_real, watched) for watched in memo.watched_roots):
        return None
    for changed in memo.changed_paths:
        if _is_contained(changed, root_real) or _is_contained(root_real, changed):
            return None
    return prior


def _release_notes_page(
    planning: PlanningEvaluation, item: ValidatedReleaseNotes
) -> InventoryPage:
    """Generated notes page: link extraction and routing only, no authored-page checks."""

    context, target = item.context, item.target
    component = next(
        component
        for component in planning.site.components
        if component.slug == context.component_slug
    )
    relative_path = f"{target.segment}/index.md"
    return InventoryPage(
        input_id=f"releaseNotes:{context.component_slug}:{context.artifact_key}:{context.version}",
        component_slug=context.component_slug,
        artifact_key=context.artifact_key,
        relative_path=relative_path,
        routed_relative_path=relative_path,
        source_path=target.source_path,
        base_public_path=public_path_for_context(component.publication, context),
        translation_key=None,
        extracted_links=extract_link_references(source_path=target.source_path, text=item.text),
    )


def _page_root_contexts(planning: PlanningEvaluation) -> tuple[_PageRootContext, ...]:
    site = getattr(planning, "site", None)
    components = getattr(site, "components", ()) if site is not None else ()
    components_by_slug = {component.slug: component for component in components}
    contexts: list[_PageRootContext] = []
    for local_input in planning.local_inputs:
        if local_input.readiness.status is not MaterializationStatus.PRESENT:
            continue
        if local_input.identity.input_kind not in _PAGE_INPUT_KINDS:
            continue
        if local_input.identity.input_kind is MaterializationInputKind.SITE_PAGES:
            contexts.append(
                _PageRootContext(
                    root=local_input.expected_local_path,
                    input_id=_format_input_id(local_input.identity),
                    component_slug=None,
                    artifact_key=None,
                    base_public_path="/",
                    localization=None,
                )
            )
            continue
        selected_context = _selected_context_for_input(planning, local_input)
        component = components_by_slug.get(local_input.identity.component_slug)
        if selected_context is None:
            contexts.append(
                _PageRootContext(
                    root=local_input.expected_local_path,
                    input_id=_format_input_id(local_input.identity),
                    component_slug=local_input.identity.component_slug,
                    artifact_key=local_input.identity.artifact_key,
                    base_public_path=(
                        component.publication.component_path if component is not None else "/"
                    ),
                    localization=(component.localization if component is not None else None),
                )
            )
            continue
        contexts.append(
            _PageRootContext(
                root=local_input.expected_local_path,
                input_id=_format_input_id(local_input.identity),
                component_slug=selected_context.component_slug,
                artifact_key=selected_context.artifact_key,
                exclusions=selected_context.source_exclusions or context_exclusions(selected_context.kind.value),
                base_public_path=public_path_for_context(
                    components_by_slug[selected_context.component_slug].publication,
                    selected_context,
                ),
                localization=components_by_slug[selected_context.component_slug].localization,
            )
        )

    for component in components:
        if component.pages_root is None:
            continue
        contexts.append(
            _PageRootContext(
                root=component.pages_root,
                input_id=f"componentPages:{component.slug}",
                component_slug=component.slug,
                artifact_key=None,
                base_public_path=component.publication.component_path,
                localization=component.localization,
            )
        )
    excluded_files = tuple(Path(item.expected_local_path) for item in planning.snapshot_inputs)
    return tuple(replace(context, excluded_files=excluded_files) for context in contexts)


@dataclass(slots=True)
class _ScannedEntries:
    """A root walk's pages by resolved path, and whether they are all of its
    pages determined by their own paths: no symlink and no listing failure."""

    pages: dict[str, RememberedRootPage] = field(default_factory=dict)
    complete: bool = True


def _updated_root_scan(
    context: _PageRootContext,
    memo: EvaluationMemo,
    root_key: str,
    *,
    collector: DiagnosticCollector,
    cache: BuildCache,
    max_pages: int,
) -> RememberedRootScan | None:
    """Return a root's last scan updated for the reported changes within it.

    Each changed path within the root must be a regular file, or gone and
    not a directory of the last scan's pages; it is scanned again, dropped,
    or ignored as the walk would. Any other change, or a root whose last
    scan met a symlink, means the root is walked instead. Diagnostics of
    the pages kept are replayed.
    """

    prior = memo.root_scans.get(root_key)
    if prior is None or prior.entries is None or prior.context != context:
        return None
    root_real = os.path.realpath(context.root)
    if not any(_is_contained(root_real, watched) for watched in memo.watched_roots):
        return None
    excluded = {Path(item).as_posix() for item in context.exclusions}
    if "." in excluded:
        return None
    excluded_files = {str(path) for path in context.excluded_files}
    prefix = root_real if root_real.endswith("/") else root_real + "/"
    rescanned: dict[str, str] = {}
    removed: set[str] = set()
    for changed in memo.changed_paths:
        if _is_contained(root_real, changed):
            return None
        if not changed.startswith(prefix):
            continue
        relative_path = changed[len(prefix):]
        parts = relative_path.split("/")
        if changed in excluded_files or any(
            "/".join(parts[: index + 1]) in excluded for index in range(len(parts))
        ):
            continue
        try:
            status = os.lstat(changed)
        except FileNotFoundError:
            below = changed + "/"
            if any(path.startswith(below) for path in prior.entries):
                return None
            removed.add(changed)
            continue
        except OSError:
            return None
        if not stat.S_ISREG(status.st_mode):
            return None
        if is_supported_page_path(Path(changed)):
            rescanned[changed] = relative_path
        else:
            removed.add(changed)
    if not rescanned and not removed:
        return prior
    if len(prior.entries.keys() - removed | rescanned.keys()) >= max_pages:
        return None

    partition = context.component_slug or SITE_PARTITION
    entries: dict[str, RememberedRootPage] = {}
    diagnostics: list[PipelineDiagnosticEntry] = []
    for path, entry in prior.entries.items():
        if path in removed or path in rescanned:
            continue
        collector.extend(entry.diagnostics)
        if entry.record is not None:
            reuse_scan_record(entry.record[0], key=entry.record[1], cache=cache, partition=partition)
        entries[path] = entry
    for path, relative_path in sorted(rescanned.items(), key=lambda item: item[1]):
        mark = collector.mark()
        records: list[tuple[PageScanRecord, str | None]] = []
        page = _scan_page_file(
            entry=context.root / relative_path,
            relative_path=relative_path,
            context=context,
            collector=collector,
            cache=cache,
            remembered=memo.page_scans,
            records=records,
        )
        entries[path] = RememberedRootPage(page, records[0] if records else None, collector.added_since(mark))
    for entry in entries.values():
        diagnostics.extend(entry.diagnostics)
    return RememberedRootScan(
        context,
        tuple(_ordered_pages([entry.page for entry in entries.values()])),
        tuple(diagnostics),
        tuple(entry.record for entry in entries.values() if entry.record is not None),
        entries,
    )


def _scan_page_root(
    *,
    context: _PageRootContext,
    collector: DiagnosticCollector,
    max_pages: int,
    cache: BuildCache,
    remembered: dict[str, RememberedPageScan] | None = None,
    records: list[tuple[PageScanRecord, str | None]] | None = None,
    scanned: _ScannedEntries | None = None,
) -> list[InventoryPage]:
    if max_pages <= 0:
        return []
    root_real = str(context.root.resolve(strict=False))
    excluded = {Path(item).as_posix() for item in context.exclusions}
    excluded_files = {str(path) for path in context.excluded_files}
    pages: list[InventoryPage] = []
    seen_dirs: set[str] = set()
    # Whether each remembered page's context equals this root's, by identity.
    context_matches: dict[int, tuple[object, bool]] = {}
    # Directory path, its root-relative prefix, and its resolved path.
    stack = [(str(context.root), "", root_real)]

    while stack:
        directory, relative_dir, directory_real = stack.pop()
        if directory_real in seen_dirs:
            continue
        seen_dirs.add(directory_real)
        try:
            with os.scandir(directory) as entries:
                while len(pages) < max_pages:
                    # Bound each batch by the remaining page budget so discovery
                    # never pre-enumerates entries beyond a decisive limit hit.
                    # The accepted inventory is normalized below after discovery.
                    batch = sorted(
                        islice(entries, max_pages - len(pages)),
                        key=lambda entry: entry.name,
                    )
                    if not batch:
                        break
                    for entry in batch:
                        relative_path = relative_dir + entry.name
                        # Only a symlink resolves elsewhere than below its resolved directory.
                        is_link = entry.is_symlink()
                        if is_link and scanned is not None:
                            scanned.complete = False
                        entry_real = (
                            os.path.realpath(entry.path)
                            if is_link
                            else f"{directory_real.rstrip('/')}/{entry.name}"
                        )
                        # Excluded ancestors were not entered, so an exact match suffices.
                        if entry_real in excluded_files or "." in excluded or relative_path in excluded:
                            continue
                        if is_link and not _is_contained(entry_real, root_real):
                            collector.add(
                                severity=DiagnosticSeverity.ERROR,
                                code=diagnostic_codes.PAGE_PATH_OUTSIDE_ROOT,
                                message=(
                                    f"Scanned page path {relative_path} for {context.input_id} resolves outside the declared source root"
                                ),
                                component_slug=context.component_slug,
                                artifact_key=context.artifact_key,
                                details={"inputId": context.input_id, "path": relative_path},
                            )
                            continue
                        if entry.is_dir():
                            # Directory symlinks are aliases rather than authored
                            # subtrees. Staging's Path.rglob traversal follows the
                            # same rule; contained file symlinks remain accepted.
                            if is_link:
                                continue
                            stack.append((entry.path, relative_path + "/", entry_real))
                            continue
                        mark = collector.mark()
                        record_count = len(records) if records is not None else 0
                        if remembered is not None and (
                            page := _remembered_page(
                                entry=entry,
                                relative_path=relative_path,
                                context=context,
                                collector=collector,
                                cache=cache,
                                remembered=remembered,
                                context_matches=context_matches,
                                records=records,
                            )
                        ) is not None:
                            pages.append(page)
                            _add_scanned_entry(scanned, entry_real, page, collector, mark, records, record_count)
                            if len(pages) >= max_pages:
                                return _ordered_pages(pages)
                            continue
                        entry_path = Path(entry.path)
                        if not is_supported_page_path(entry_path):
                            continue
                        page = _scan_page_file(
                            entry=entry_path,
                            relative_path=relative_path,
                            context=context,
                            collector=collector,
                            cache=cache,
                            remembered=remembered,
                            records=records,
                        )
                        pages.append(page)
                        _add_scanned_entry(scanned, entry_real, page, collector, mark, records, record_count)
                        if len(pages) >= max_pages:
                            return _ordered_pages(pages)
        except OSError as exc:
            if scanned is not None:
                scanned.complete = False
            _add_scan_failure(context=context, collector=collector, reason=str(exc))
    return _ordered_pages(pages)


def _add_scanned_entry(
    entries: _ScannedEntries | None,
    path: str,
    page: InventoryPage,
    collector: DiagnosticCollector,
    mark: int,
    records: list[tuple[PageScanRecord, str | None]] | None,
    record_count: int,
) -> None:
    if entries is None:
        return
    record = records[record_count] if records is not None and len(records) > record_count else None
    entries.pages[path] = RememberedRootPage(page, record, collector.added_since(mark))


def _remembered_page(
    *,
    entry: os.DirEntry[str],
    relative_path: str,
    context: _PageRootContext,
    collector: DiagnosticCollector,
    cache: BuildCache,
    remembered: dict[str, RememberedPageScan],
    context_matches: dict[int, tuple[object, bool]],
    records: list[tuple[PageScanRecord, str | None]] | None = None,
) -> InventoryPage | None:
    """Return the remembered page of an unchanged file in an equal context."""

    prior = remembered.get(entry.path)
    if prior is None or prior.page is None or prior.page.relative_path != relative_path:
        return None
    match = context_matches.get(id(prior.context))
    if match is None or match[0] is not prior.context:
        match = (prior.context, prior.context == context)
        context_matches[id(prior.context)] = match
    if not match[1]:
        return None
    try:
        status = entry.stat()
    except OSError:
        return None
    if prior.file_status != (
        status.st_dev,
        status.st_ino,
        status.st_size,
        status.st_mtime_ns,
        status.st_ctime_ns,
    ):
        return None
    partition = context.component_slug or SITE_PARTITION
    reuse_scan_record(prior.record, key=prior.cache_key, cache=cache, partition=partition)
    if records is not None:
        records.append((prior.record, prior.cache_key))
    _add_record_diagnostics(
        record=prior.record,
        relative_path=relative_path,
        context=context,
        collector=collector,
    )
    return prior.page


def _is_contained(path: str, root: str) -> bool:
    """``Path(path).is_relative_to(Path(root))`` for resolved absolute paths."""

    return path == root or path.startswith(root if root.endswith("/") else root + "/")


def _ordered_pages(pages: list[InventoryPage]) -> list[InventoryPage]:
    """Return one root inventory in stable repository-relative path order."""

    pages.sort(key=lambda page: page.relative_path)
    return pages


def _scan_page_file(
    *,
    entry: Path,
    relative_path: str,
    context: _PageRootContext,
    collector: DiagnosticCollector,
    cache: BuildCache,
    remembered: dict[str, RememberedPageScan] | None = None,
    records: list[tuple[PageScanRecord, str | None]] | None = None,
) -> InventoryPage:
    partition = context.component_slug or SITE_PARTITION
    path = str(entry)
    file_status: tuple[int, ...] | None = None
    if remembered is not None:
        try:
            status = entry.stat()
        except OSError:
            pass
        else:
            file_status = (
                status.st_dev,
                status.st_ino,
                status.st_size,
                status.st_mtime_ns,
                status.st_ctime_ns,
            )
            prior = remembered.get(path)
            if prior is not None and prior.file_status == file_status:
                reuse_scan_record(prior.record, key=prior.cache_key, cache=cache, partition=partition)
                if records is not None:
                    records.append((prior.record, prior.cache_key))
                page = _scanned_page(
                    record=prior.record,
                    entry=entry,
                    relative_path=relative_path,
                    context=context,
                    collector=collector,
                )
                remembered[path] = RememberedPageScan(file_status, prior.cache_key, prior.record, context, page)
                return page
    try:
        text = entry.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        collector.add(
            severity=DiagnosticSeverity.ERROR,
            code=diagnostic_codes.PAGE_READ_FAILED,
            message=f"Could not read page content {relative_path} for {context.input_id}",
            component_slug=context.component_slug,
            artifact_key=context.artifact_key,
            details={"inputId": context.input_id, "path": relative_path, "reason": str(exc)},
        )
        return _page_record(
            context=context,
            entry=entry,
            relative_path=relative_path,
            translation_key=None,
            extracted_links=(),
        )

    cache_key, record = scan_page_text_keyed(
        text,
        suffix=entry.suffix,
        cache=cache,
        partition=partition,
    )
    if records is not None:
        records.append((record, cache_key))
    page = _scanned_page(
        record=record,
        entry=entry,
        relative_path=relative_path,
        context=context,
        collector=collector,
    )
    # A file changed within the timestamp granularity could change again
    # without changing its status, so only settled files are remembered.
    if (
        remembered is not None
        and file_status is not None
        and time.time_ns() - max(file_status[3], file_status[4]) > _SETTLED_NS
    ):
        remembered[path] = RememberedPageScan(file_status, cache_key, record, context, page)
    return page


def _scanned_page(
    *,
    record: PageScanRecord,
    entry: Path,
    relative_path: str,
    context: _PageRootContext,
    collector: DiagnosticCollector,
) -> InventoryPage:
    _add_record_diagnostics(
        record=record,
        relative_path=relative_path,
        context=context,
        collector=collector,
    )
    return _page_record(
        context=context,
        entry=entry,
        relative_path=relative_path,
        translation_key=record.translation_key,
        extracted_links=record.extracted_links,
    )


def _add_record_diagnostics(
    *,
    record: PageScanRecord,
    relative_path: str,
    context: _PageRootContext,
    collector: DiagnosticCollector,
) -> None:
    if record.front_matter_problem is not None:
        collector.add(
            severity=DiagnosticSeverity.ERROR,
            code=diagnostic_codes.PAGE_FRONT_MATTER_INVALID,
            message=(
                f"Page front matter for {relative_path} in {context.input_id} "
                f"is {record.front_matter_problem.value}"
            ),
            component_slug=context.component_slug,
            artifact_key=context.artifact_key,
            details={
                "inputId": context.input_id,
                "path": relative_path,
                **(
                    {"reason": record.front_matter_problem_reason}
                    if record.front_matter_problem_reason is not None
                    else {}
                ),
            },
        )
        return
    if record.uses_reserved_namespace:
        collector.add(
            severity=DiagnosticSeverity.ERROR,
            code=diagnostic_codes.PAGE_RESERVED_NAMESPACE,
            message=f"Page front matter for {relative_path} in {context.input_id} uses the reserved pipeline namespace",
            component_slug=context.component_slug,
            artifact_key=context.artifact_key,
            details={"inputId": context.input_id, "path": relative_path, "field": "pipeline"},
        )
    if record.translation_key_problem_reason is not None:
        collector.add(
            severity=DiagnosticSeverity.ERROR,
            code=diagnostic_codes.PAGE_FRONT_MATTER_INVALID,
            message=f"Page front matter for {relative_path} in {context.input_id} is invalid",
            component_slug=context.component_slug,
            artifact_key=context.artifact_key,
            details={"inputId": context.input_id, "path": relative_path, "reason": record.translation_key_problem_reason},
        )


def _page_record(
    *,
    context: _PageRootContext,
    entry: Path,
    relative_path: str,
    translation_key: str | None,
    extracted_links: tuple[ExtractedLinkReference, ...],
) -> InventoryPage:
    _, _, routed_relative_path = detect_locale(Path(relative_path), context.localization)
    return InventoryPage(
        input_id=context.input_id,
        component_slug=context.component_slug,
        artifact_key=context.artifact_key,
        relative_path=relative_path,
        routed_relative_path=routed_relative_path.as_posix(),
        source_path=entry,
        base_public_path=context.base_public_path,
        translation_key=translation_key,
        extracted_links=tuple(extracted_links),
    )


def _selected_context_for_input(
    planning: PlanningEvaluation, local_input: ResolvedLocalInput
) -> SelectedVersionContext | None:
    identity = local_input.identity
    selected_versions = getattr(planning, "selected_versions", None)
    contexts = getattr(selected_versions, "contexts", ()) if selected_versions else ()
    for context in contexts:
        if _matches_input_context(identity, context):
            return context
    return None


def _matches_input_context(
    identity: LocalInputIdentity, context: SelectedVersionContext
) -> bool:
    return (
        identity.input_kind is context.input_kind
        and identity.component_slug == context.component_slug
        and identity.artifact_key == context.artifact_key
        and identity.release_line == context.release_line
        and identity.version == context.version
        and identity.ref == context.ref
        and identity.tag == context.tag
        and identity.commit_sha == context.commit_sha
    )


def _add_scan_failure(
    *, context: _PageRootContext, collector: DiagnosticCollector, reason: str
) -> None:
    collector.add(
        severity=DiagnosticSeverity.ERROR,
        code=diagnostic_codes.PAGE_READ_FAILED,
        message=f"Could not scan page input {context.input_id}",
        component_slug=context.component_slug,
        artifact_key=context.artifact_key,
        details={"inputId": context.input_id, "reason": reason},
    )


def _format_input_id(identity: LocalInputIdentity) -> str:
    parts = [identity.input_kind.value]
    if identity.component_slug is not None:
        parts.append(identity.component_slug)
    if identity.artifact_key is not None:
        parts.append(identity.artifact_key)
    if identity.release_line is not None:
        parts.append(identity.release_line)
    if identity.version is not None:
        parts.append(identity.version)
    if identity.ref is not None:
        parts.append(identity.ref)
    return ":".join(parts)
