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

"""Native event subscription and path filtering for the watch command."""

from __future__ import annotations

import os
import stat
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from itertools import chain
from pathlib import Path

from watchfiles import Change, DefaultFilter, watch

from buildish_site_pipeline.models.enums import ContextAction
from buildish_site_pipeline.staging.ownership import source_root_for_context
from buildish_site_pipeline.staging.types import EffectiveBuildPlan

_WATCH_DEBOUNCE_MS = 250
_WATCH_STEP_MS = 50
# A dirty set is complete once a read times out without changes, so this
# timeout is the quiet period every rebuild waits for after the last change.
_WATCH_RUST_TIMEOUT_MS = 50
# Covers coarse file-system timestamps and the kernel's coarse clock.
_CHANGE_TIME_MARGIN_NS = 2_000_000_000


class _WatchEventStream:
    """Coalescing wrapper around watchfiles with pipeline-output filtering."""

    def __init__(
        self,
        *,
        watch_roots: tuple[Path, ...],
        stage_root: Path,
        work_root: Path,
        report_output: Path | None,
        event_output: Path | None,
        stop_event: threading.Event,
    ) -> None:
        self._stage_root = stage_root.resolve(strict=False)
        self._work_root = work_root.resolve(strict=False)
        self._report_output = (
            report_output.resolve(strict=False) if report_output is not None else None
        )
        self._event_output = (
            event_output.resolve(strict=False) if event_output is not None else None
        )
        self._stop_event = stop_event
        self._default_filter = DefaultFilter()
        self._owned_roots, self._owned_name_prefixes = _pipeline_owned_prefixes(
            stage_root=stage_root,
            resolved_stage_root=self._stage_root,
            work_root=work_root,
            resolved_work_root=self._work_root,
        )
        self._watch_roots = watch_roots
        self._raw_events = self._open_raw_events(watch_roots)

    @property
    def watch_roots(self) -> tuple[Path, ...]:
        """Return the roots owned by the current native watcher."""

        return self._watch_roots

    def prime(self) -> bool:
        """Advance through a timeout so native watch registration is complete."""

        return self.collect_dirty_paths(wait_for_first=False) is not None

    def replace_watch_roots(self, watch_roots: tuple[Path, ...]) -> bool:
        """Replace and prime the native watcher for a changed root set.

        Callers must reconcile the full pipeline state after this handoff. That
        reconciliation covers changes made after the preceding scan but before
        the replacement watcher completed registration.
        """

        if watch_roots == self._watch_roots:
            return not self._stop_event.is_set()
        self._close_raw_events(self._raw_events)
        self._watch_roots = watch_roots
        self._raw_events = self._open_raw_events(watch_roots)
        return self.prime()

    def changed_since(
        self,
        started_ns: int,
        *,
        listings_before: Mapping[str, frozenset[str]],
        roots: tuple[Path, ...] = (),
    ) -> tuple[Path, ...]:
        """Return paths under ``roots``, or else the watch roots, changed since
        ``started_ns``; see ``changed_watch_paths``."""

        return changed_watch_paths(
            roots or self._watch_roots,
            started_ns,
            keep=lambda path: self._watch_filter(Change.modified, path),
            listings_before=listings_before,
        )

    def _open_raw_events(
        self, watch_roots: tuple[Path, ...]
    ) -> Iterator[set[tuple[Change, str]]]:
        return watch(
            *(str(path) for path in watch_roots),
            watch_filter=self._watch_filter,
            debounce=_WATCH_DEBOUNCE_MS,
            step=_WATCH_STEP_MS,
            stop_event=self._stop_event,
            rust_timeout=_WATCH_RUST_TIMEOUT_MS,
            yield_on_timeout=True,
            raise_interrupt=False,
        )

    def collect_dirty_paths(self, *, wait_for_first: bool) -> tuple[Path, ...] | None:
        """Return one coalesced dirty set, or ``None`` when shutdown was requested."""

        if self._stop_event.is_set():
            return None

        dirty_paths: list[Path] = []
        while True:
            if self._stop_event.is_set():
                return None
            raw_changes = next(self._raw_events, None)
            if raw_changes is None:
                return None
            if not raw_changes:
                if dirty_paths:
                    return _coalesce_dirty_paths(dirty_paths)
                if not wait_for_first or self._stop_event.is_set():
                    return None if self._stop_event.is_set() else ()
                continue
            dirty_paths.extend(
                Path(changed_path).resolve(strict=False)
                for _, changed_path in raw_changes
            )

    def close(self) -> None:
        """Close the current native watcher iterator."""

        self._close_raw_events(self._raw_events)

    @staticmethod
    def _close_raw_events(
        raw_events: Iterator[set[tuple[Change, str]]],
    ) -> None:
        close = getattr(raw_events, "close", None)
        if callable(close):
            close()

    def _watch_filter(self, change: Change, changed_path: str) -> bool:
        # Publishing replaces the stage, which reports every file in it; reject
        # such paths lexically before the resolving check below.
        if changed_path.startswith(self._owned_name_prefixes) or any(
            changed_path == root or changed_path.startswith(root + "/")
            for root in self._owned_roots
        ):
            return False
        return self._default_filter(
            change, changed_path
        ) and not _is_pipeline_owned_path(
            path=Path(changed_path),
            stage_root=self._stage_root,
            work_root=self._work_root,
            report_output=self._report_output,
            event_output=self._event_output,
        )


@contextmanager
def _open_watch_event_stream(
    *,
    watch_roots: tuple[Path, ...],
    stage_root: Path,
    work_root: Path,
    report_output: Path | None,
    event_output: Path | None,
    stop_event: threading.Event,
) -> Iterator[_WatchEventStream]:
    """Open one watchfiles-backed event stream for the steady-state loop."""

    event_stream = _WatchEventStream(
        watch_roots=watch_roots,
        stage_root=stage_root,
        work_root=work_root,
        report_output=report_output,
        event_output=event_output,
        stop_event=stop_event,
    )
    try:
        yield event_stream
    finally:
        event_stream.close()


def _derive_watch_roots(
    *,
    site_root: Path,
    catalog_path: Path,
    provider_snapshot_path: Path | None,
    planning_roots: tuple[Path, ...],
) -> tuple[Path, ...]:
    """Keep the watch scope narrow while preserving config and provider visibility."""

    return _coalesce_dirty_paths(
        (
            site_root.resolve(strict=False),
            catalog_path.resolve(strict=False),
            *(
                (provider_snapshot_path.resolve(strict=False),)
                if provider_snapshot_path is not None
                else ()
            ),
            *(root.resolve(strict=False) for root in planning_roots),
        ),
    )


def _build_plan_watch_roots(build_plan: EffectiveBuildPlan) -> tuple[Path, ...]:
    """Collect concrete local inputs that can invalidate an incremental build."""

    return tuple(
        candidate
        for candidate in (
            build_plan.site.site_pages_root,
            build_plan.site.site_assets_root,
            *(asset.source_path for asset in build_plan.site.vendor_assets),
            *(
                path
                for component in build_plan.site.components
                for path in (
                    component.metadata_file,
                    component.pages_root,
                    component.assets_root,
                    component.content_source.local_dir
                    if component.content_source is not None
                    else None,
                )
            ),
        )
        if candidate is not None
    )


def directory_listings(directories: Iterable[Path]) -> dict[str, frozenset[str]]:
    """Return the entry names of each existing directory, keyed by its resolved path."""

    listings: dict[str, frozenset[str]] = {}
    for directory in directories:
        resolved = directory.resolve(strict=False)
        try:
            listings[str(resolved)] = frozenset(entry.name for entry in resolved.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            continue
    return listings


def changed_watch_paths(
    watch_roots: tuple[Path, ...],
    started_ns: int,
    *,
    keep: Callable[[str], bool],
    listings_before: Mapping[str, frozenset[str]],
) -> tuple[Path, ...]:
    """Return paths under ``watch_roots`` whose status changed since ``started_ns``.

    This covers the time before a native watcher was registered. The change
    time also moves when a file is renamed, when a directory gains or loses
    entries, and when a write sets an older modification time. A watch root
    that no longer exists counts as changed. ``keep`` filters paths as the
    watcher does.

    Directories that hold pipeline output change whenever the pipeline
    writes, so ``listings_before`` holds their entries from ``started_ns``;
    for them, entries added or removed since then count as changed instead.
    """

    threshold = started_ns - _CHANGE_TIME_MARGIN_NS
    changed: list[Path] = []
    pending: list[str] = []

    def directory_changed(path: str) -> None:
        listing_before = listings_before.get(path)
        if listing_before is None:
            changed.append(Path(path))
            return
        try:
            listing_now = frozenset(entry.name for entry in Path(path).iterdir())
        except FileNotFoundError:
            changed.append(Path(path))
            return
        changed.extend(
            Path(path, name)
            for name in sorted(listing_before ^ listing_now)
            if keep(str(Path(path, name)))
        )

    for root in watch_roots:
        try:
            root_status = os.lstat(root)
        except FileNotFoundError:
            changed.append(root)
            continue
        if not keep(str(root)):
            continue
        is_directory = stat.S_ISDIR(root_status.st_mode)
        if _status_changed_since(root_status, threshold):
            if is_directory:
                directory_changed(str(root))
            else:
                changed.append(root)
        if is_directory:
            pending.append(str(root))
    while pending:
        try:
            entries = list(os.scandir(pending.pop()))
        except FileNotFoundError:
            continue
        for entry in entries:
            is_directory = entry.is_dir(follow_symlinks=False)
            # Unchanged files need no filtering; directories are filtered to prune them.
            if is_directory and not keep(entry.path):
                continue
            try:
                entry_changed = _status_changed_since(entry.stat(follow_symlinks=False), threshold)
            except FileNotFoundError:
                continue
            if entry_changed:
                if is_directory:
                    directory_changed(entry.path)
                elif keep(entry.path):
                    changed.append(Path(entry.path))
            if is_directory:
                pending.append(entry.path)
    return _coalesce_dirty_paths(changed) if changed else ()


def _status_changed_since(status: os.stat_result, threshold_ns: int) -> bool:
    return max(status.st_mtime_ns, status.st_ctime_ns) >= threshold_ns


def _build_plan_input_roots(build_plan: EffectiveBuildPlan) -> tuple[Path, ...]:
    """Collect the files and trees a build reads.

    Narrower than ``_build_plan_watch_roots``, which watches whole component
    checkouts: a build reads only their pages, assets, metadata and the
    source trees of their documentation contexts.
    """

    return tuple(
        candidate
        for candidate in (
            build_plan.site.site_pages_root,
            build_plan.site.site_assets_root,
            *(asset.source_path for asset in build_plan.site.vendor_assets),
            *(
                path
                for component in build_plan.site.components
                for path in (component.metadata_file, component.pages_root, component.assets_root)
            ),
            *(
                source_root_for_context(root, context)
                for context in build_plan.selected_versions
                if context.action is ContextAction.DOCS
                for root in (context.docs_root, context.assets_root)
            ),
        )
        if candidate is not None
    )


def _coalesce_dirty_paths(paths: tuple[Path, ...] | list[Path]) -> tuple[Path, ...]:
    """Deduplicate noisy changed-path bursts into the smallest ancestor set."""

    # Each path's directory is resolved, but not its own name: a symlink that
    # changed is reported as itself rather than as its target. The paths are
    # absolute and normalized, so a path's ancestors are its prefixes up to
    # each separator, and its depth is its separator count.
    kept: set[str] = set()
    coalesced: list[Path] = []
    for path in sorted(
        {_resolved_directory(candidate) for candidate in paths},
        key=lambda item: (0 if item == "/" else item.count("/"), item),
    ):
        if path in kept or "/" in kept or any(
            path[:index] in kept for index in range(1, len(path)) if path[index] == "/"
        ):
            continue
        kept.add(path)
        coalesced.append(Path(path))
    return tuple(coalesced)


def _resolved_directory(path: Path) -> str:
    """Return ``path`` absolute and normalized, with its directory resolved."""

    normalized = os.path.normpath(Path(path).absolute())
    directory, _, name = normalized.rpartition("/")
    if not name:
        return normalized
    return f"{os.path.realpath(directory or '/').rstrip('/')}/{name}"


def _pipeline_owned_prefixes(
    *, stage_root: Path, resolved_stage_root: Path, work_root: Path, resolved_work_root: Path
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return path strings below which ``_is_pipeline_owned_path`` always holds.

    The first tuple holds owned directories, the second prefixes of owned
    sibling names: the stage's temporary and backup directories. The stage
    and work roots are included as passed and resolved, since reported paths
    use the form a watch root was registered with; a path lexically below
    either form resolves below the resolved root unless it passes through a
    symlink: stage validation rejects symlinks, and the pipeline creates
    none in the work tree.
    """

    site_root = resolved_stage_root.parent
    roots = {
        str(path)
        for path in (
            stage_root.absolute(),
            resolved_stage_root,
            work_root.absolute(),
            resolved_work_root,
            site_root / "build",
            site_root / "resources/_gen",
        )
    }
    return tuple(sorted(roots)), (str(site_root / f".{resolved_stage_root.name}."),)


def _is_pipeline_owned_path(
    *,
    path: Path,
    stage_root: Path,
    work_root: Path,
    report_output: Path | None,
    event_output: Path | None,
) -> bool:
    """Return whether a path belongs to watch-owned or renderer-generated output."""

    normalized_path = path.resolve(strict=False)
    normalized_stage_root = stage_root.resolve(strict=False)
    normalized_work_root = work_root.resolve(strict=False)
    normalized_site_root = normalized_stage_root.parent
    if normalized_path == normalized_stage_root or normalized_path.is_relative_to(
        normalized_stage_root
    ):
        return True
    if normalized_path == normalized_work_root or normalized_path.is_relative_to(
        normalized_work_root
    ):
        return True
    generated_build_root = normalized_site_root / "build"
    if normalized_path == generated_build_root or normalized_path.is_relative_to(
        generated_build_root
    ):
        return True
    generated_resource_parent = normalized_site_root / "resources"
    generated_resource_root = generated_resource_parent / "_gen"
    if normalized_path == generated_resource_parent:
        return True
    if normalized_path == generated_resource_root or normalized_path.is_relative_to(
        generated_resource_root
    ):
        return True

    stage_parent = normalized_site_root
    stage_temp_prefix = f".{normalized_stage_root.name}."
    stage_backup_prefix = f".{normalized_stage_root.name}.backup."
    for candidate in chain((normalized_path,), normalized_path.parents):
        if candidate.parent == stage_parent and (
            candidate.name.startswith(stage_temp_prefix)
            or candidate.name.startswith(stage_backup_prefix)
        ):
            return True

    if report_output is not None:
        normalized_report_output = report_output.resolve(strict=False)
        if normalized_path == normalized_report_output:
            return True
        if (
            normalized_path.parent == normalized_report_output.parent
            and normalized_path.name.startswith(
                f".{normalized_report_output.name}.",
            )
        ):
            return True

    if event_output is None:
        return False
    normalized_event_output = event_output.resolve(strict=False)
    return normalized_path == normalized_event_output
