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

"""Visible-stage publication and integrity checks."""

from __future__ import annotations

from collections.abc import Callable

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from buildish_site_pipeline.cli.errors import (
    RetainedStageError,
    StageIntegrityError,
)
from buildish_site_pipeline.path_trust import path_resolves_through_symlink
from buildish_site_pipeline.models.enums import DocumentFormat
from buildish_site_pipeline.models.loading import load_stage_manifest

from .incremental_metadata import load_retained_stage_incremental_state


@dataclass(frozen=True, slots=True)
class StagePublicationResult:
    """Paths of one successfully published visible stage tree."""

    stage_root: Path
    manifest_path: Path


def finalize_stage_publication(
    *,
    candidate_stage_root: Path,
    stage_root: Path,
    allow_replace_existing: bool = False,
    remove_replaced_stage: Callable[[Path], None] | None = None,
) -> StagePublicationResult:
    """Publish a previously materialized candidate stage tree atomically.

    After a successful replacement, the previous stage, moved aside, is
    removed with ``remove_replaced_stage`` when given, which may defer it.
    """

    validate_visible_stage_target_path(stage_root)
    normalized_candidate_root = candidate_stage_root.resolve(strict=False)
    normalized_stage_root = stage_root.resolve(strict=False)
    candidate_entries = _validate_candidate_stage_root(normalized_candidate_root)
    _validate_publication_filesystems(
        candidate_stage_root=normalized_candidate_root,
        stage_root=normalized_stage_root,
    )
    if allow_replace_existing:
        _validate_replaceable_stage_root(
            stage_root=normalized_stage_root,
            candidate_stage_root=normalized_candidate_root,
            candidate_entries=candidate_entries,
        )
        return _replace_stage_root(
            candidate_stage_root=normalized_candidate_root,
            stage_root=normalized_stage_root,
            remove_replaced_stage=remove_replaced_stage,
        )

    _validate_initial_stage_root(normalized_stage_root)
    if normalized_stage_root.exists():
        normalized_stage_root.rmdir()
    normalized_candidate_root.replace(normalized_stage_root)
    _fsync_published_stage(normalized_stage_root)
    return StagePublicationResult(
        stage_root=normalized_stage_root,
        manifest_path=normalized_stage_root / "manifest.json",
    )


def validate_visible_stage_target_path(stage_root: Path) -> None:
    """Reject visible stage targets that resolve through symlinked parents."""

    absolute_stage_root = (
        stage_root if stage_root.is_absolute() else stage_root.absolute()
    )
    parent_path = absolute_stage_root.parent
    if path_resolves_through_symlink(parent_path):
        raise StageIntegrityError(
            f"Stage root parent directory resolves through a symlink: {parent_path}"
        )
    if absolute_stage_root.exists() and absolute_stage_root.is_symlink():
        raise StageIntegrityError(
            f"Stage root must not be a symlink: {absolute_stage_root}"
        )


def validate_initial_stage_target(stage_root: Path) -> None:
    """Reject a stage root that initial publication would refuse, before building.

    Publication repeats this check, because the stage root can change while
    the build runs.
    """

    validate_visible_stage_target_path(stage_root)
    _validate_initial_stage_root(stage_root.resolve(strict=False))


def validate_materialized_stage_tree(stage_root: Path) -> dict[str, str]:
    """Reject staged trees that contain symlinked files or directories.

    Returns ``"file"`` or ``"directory"`` for every entry, by stage-relative
    path. A directory that cannot be read fails the check.
    """

    entries: dict[str, str] = {}
    pending = [(str(stage_root), "")]
    try:
        while pending:
            directory, relative_directory = pending.pop()
            with os.scandir(directory) as scanned:
                for entry in scanned:
                    if entry.is_symlink():
                        raise StageIntegrityError(
                            f"Stage tree must not contain symlinks: {entry.path}"
                        )
                    relative_path = relative_directory + entry.name
                    if entry.is_dir(follow_symlinks=False):
                        entries[relative_path] = "directory"
                        pending.append((entry.path, relative_path + "/"))
                    else:
                        entries[relative_path] = "file"
    except OSError as exc:
        raise StageIntegrityError(
            f"Could not validate stage tree integrity for {stage_root}: {exc}"
        ) from exc
    return entries


def _validate_initial_stage_root(stage_root: Path) -> None:
    if stage_root.exists() and stage_root.is_symlink():
        raise StageIntegrityError(f"Stage root must not be a symlink: {stage_root}")
    if stage_root.exists() and not stage_root.is_dir():
        raise StageIntegrityError(f"Stage root must be a directory: {stage_root}")
    if not stage_root.exists():
        return
    if any(stage_root.iterdir()):
        raise StageIntegrityError(
            f"Stage root must be absent or empty for the initial build implementation: {stage_root}",
        )


def _validate_replaceable_stage_root(
    *,
    stage_root: Path,
    candidate_stage_root: Path,
    candidate_entries: dict[str, str] | None = None,
) -> None:
    if stage_root.exists() and stage_root.is_symlink():
        raise StageIntegrityError(f"Stage root must not be a symlink: {stage_root}")
    if stage_root.exists() and not stage_root.is_dir():
        raise StageIntegrityError(f"Stage root must be a directory: {stage_root}")
    if not stage_root.exists():
        return
    manifest_path = stage_root / "manifest.json"
    if (
        not manifest_path.exists()
        or not manifest_path.is_file()
        or manifest_path.is_symlink()
    ):
        raise StageIntegrityError(
            f"Existing visible stage is not a trustworthy stage tree: {stage_root}"
        )
    existing_entries = validate_materialized_stage_tree(stage_root)
    _validate_replacement_cleanup_scope(
        stage_root=stage_root,
        candidate_stage_root=candidate_stage_root,
        existing_entries=existing_entries,
        candidate_entries=(
            candidate_entries
            if candidate_entries is not None
            else validate_materialized_stage_tree(candidate_stage_root)
        ),
    )


def _validate_candidate_stage_root(stage_root: Path) -> dict[str, str]:
    if not stage_root.exists() or not stage_root.is_dir() or stage_root.is_symlink():
        raise StageIntegrityError(
            f"Candidate stage root is not a normal directory: {stage_root}"
        )
    manifest_path = stage_root / "manifest.json"
    if (
        not manifest_path.exists()
        or not manifest_path.is_file()
        or manifest_path.is_symlink()
    ):
        raise StageIntegrityError(
            f"Candidate stage root is missing manifest.json: {stage_root}"
        )
    return validate_materialized_stage_tree(stage_root)


def _validate_replacement_cleanup_scope(
    *,
    stage_root: Path,
    candidate_stage_root: Path,
    existing_entries: dict[str, str],
    candidate_entries: dict[str, str],
) -> None:
    retired_aggregates = _retired_optional_aggregates(stage_root, candidate_stage_root)
    extra_existing_paths = sorted(existing_entries.keys() - candidate_entries.keys() - retired_aggregates)
    if extra_existing_paths:
        extra_existing_paths = _ambiguous_deletion_paths(
            stage_root=stage_root,
            extra_existing_paths=tuple(extra_existing_paths),
        )
    if extra_existing_paths:
        raise StageIntegrityError(
            "Visible stage replacement would delete paths with ambiguous ownership: "
            + ", ".join(extra_existing_paths[:5]),
        )
    changed_entry_types = sorted(
        path
        for path in existing_entries.keys() & candidate_entries.keys()
        if existing_entries[path] != candidate_entries[path]
    )
    if changed_entry_types:
        raise StageIntegrityError(
            "Visible stage replacement would change existing path types ambiguously: "
            + ", ".join(changed_entry_types[:5]),
        )


def _ambiguous_deletion_paths(
    *, stage_root: Path, extra_existing_paths: tuple[str, ...]
) -> list[str]:
    """Return visible-stage deletions that are not covered by retained unit claims."""

    manifest_path = stage_root / "manifest.json"
    try:
        manifest = load_stage_manifest(
            manifest_path.read_text(encoding="utf-8"),
            document_format=DocumentFormat.JSON,
            source_name=str(manifest_path),
        )
    except Exception:
        return list(extra_existing_paths)
    retained_state = load_retained_stage_incremental_state(
        stage_root=stage_root,
        manifest=manifest,
    )
    if retained_state is None:
        return list(extra_existing_paths)
    claimed_directories = {
        str(claim.stage_relative_path)
        for claim in retained_state.output_ownership.claims
        if claim.unit_id is not None and claim.path_kind == "directory"
    }
    claimed_files = {
        str(claim.stage_relative_path)
        for claim in retained_state.output_ownership.claims
        if claim.unit_id is not None and claim.path_kind == "file"
    }
    return [
        stage_relative_path
        for stage_relative_path in extra_existing_paths
        if not _stage_path_is_unit_owned(
            stage_relative_path=stage_relative_path,
            claimed_directories=claimed_directories,
            claimed_files=claimed_files,
        )
    ]


def _stage_path_is_unit_owned(
    *,
    stage_relative_path: str,
    claimed_directories: set[str],
    claimed_files: set[str],
) -> bool:
    """Return whether one visible-stage path is covered by a unit-owned claim."""

    if stage_relative_path in claimed_directories or stage_relative_path in claimed_files:
        return True
    return any(
        stage_relative_path.startswith(f"{claimed_directory}/")
        or claimed_directory.startswith(f"{stage_relative_path}/")
        for claimed_directory in claimed_directories
    )


def _validate_publication_filesystems(
    *, candidate_stage_root: Path, stage_root: Path
) -> None:
    stage_parent = stage_root.parent
    if not stage_parent.exists() or not stage_parent.is_dir():
        raise StageIntegrityError(
            f"Stage root parent directory does not exist: {stage_parent}"
        )
    target_device = _stat_device_id(stage_parent)
    candidate_device = _stat_device_id(candidate_stage_root)
    if candidate_device != target_device:
        raise StageIntegrityError(
            "Candidate stage root and visible stage root must live on the same filesystem "
            f"for atomic publication: {candidate_stage_root} -> {stage_root}",
        )
    if stage_root.exists() and _stat_device_id(stage_root) != target_device:
        raise StageIntegrityError(
            "Existing stage root and its parent must live on the same filesystem "
            f"for safe replacement publication: {stage_root}",
        )


def _stat_device_id(path: Path) -> int:
    return path.stat().st_dev


def _replace_stage_root(
    *,
    candidate_stage_root: Path,
    stage_root: Path,
    remove_replaced_stage: Callable[[Path], None] | None = None,
) -> StagePublicationResult:
    parent_path = stage_root.parent
    parent_path.mkdir(parents=True, exist_ok=True)
    backup_root = Path(
        tempfile.mkdtemp(prefix=f".{stage_root.name}.backup.", dir=parent_path)
    )
    shutil.rmtree(backup_root, ignore_errors=True)
    previous_stage_moved = False
    published = False
    try:
        if stage_root.exists():
            stage_root.replace(backup_root)
            previous_stage_moved = True
        candidate_stage_root.replace(stage_root)
        published = True
    except OSError as exc:
        if previous_stage_moved and backup_root.exists() and not stage_root.exists():
            try:
                backup_root.replace(stage_root)
            except OSError as rollback_exc:
                raise StageIntegrityError(
                    f"Could not finalize stage publication or roll back safely for {stage_root}: {rollback_exc}",
                ) from rollback_exc
            raise RetainedStageError(
                f"Could not finalize the newly materialized stage; retained the prior stage at {stage_root}",
            ) from exc
        raise StageIntegrityError(
            f"Could not finalize stage publication for {stage_root}: {exc}"
        ) from exc
    finally:
        if backup_root.exists():
            if published and remove_replaced_stage is not None:
                remove_replaced_stage(backup_root)
            else:
                shutil.rmtree(backup_root, ignore_errors=True)
    if published:
        _fsync_published_stage(stage_root)
    return StagePublicationResult(
        stage_root=stage_root,
        manifest_path=stage_root / "manifest.json",
    )


def _fsync_published_stage(stage_root: Path) -> None:
    """Sync the published manifest and directory entries before watch declares readiness."""

    manifest_path = stage_root / "manifest.json"
    _fsync_file(manifest_path)
    _fsync_directory(stage_root)
    _fsync_directory(stage_root.parent)


def _fsync_file(path: Path) -> None:
    fd: int | None = None
    try:
        fd = os.open(path, os.O_RDONLY)
        os.fsync(fd)
    except OSError as exc:
        raise StageIntegrityError(
            f"Could not fsync published stage file {path}: {exc}"
        ) from exc
    finally:
        if fd is not None:
            os.close(fd)


def _fsync_directory(path: Path) -> None:
    fd: int | None = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        os.fsync(fd)
    except OSError as exc:
        raise StageIntegrityError(
            f"Could not fsync published stage directory {path}: {exc}"
        ) from exc
    finally:
        if fd is not None:
            os.close(fd)


def _retired_optional_aggregates(
    stage_root: Path, candidate_stage_root: Path
) -> set[str]:
    """Allow optional metadata to disappear only when the new manifest retires it."""
    try:
        previous = load_stage_manifest(
            (stage_root / "manifest.json").read_text(encoding="utf-8"),
            document_format=DocumentFormat.JSON,
            source_name="previous manifest",
        )
        current = load_stage_manifest(
            (candidate_stage_root / "manifest.json").read_text(encoding="utf-8"),
            document_format=DocumentFormat.JSON,
            source_name="candidate manifest",
        )
    except Exception:
        return set()
    optional_fields = (
        "providers",
        "releases",
        "candidates",
        "refs",
        "translations",
        "compatibility",
        "mounts",
        "content_index",
        "diagnostics",
    )
    return {
        str(value)
        for name in optional_fields
        if (value := getattr(previous.data_files, name)) is not None
        and getattr(current.data_files, name) is None
    }
